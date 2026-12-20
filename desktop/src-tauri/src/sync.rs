use crate::state::AppState;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tauri_plugin_notification::NotificationExt;

const MAX_PREFETCH_FILE_BYTES: usize = 12 * 1024 * 1024;
const PREFETCH_CHAT_LIMIT: usize = 30;
const PREFETCH_GALLERY_THUMBS: usize = 80;

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

#[derive(Debug, Clone)]
pub enum ProbeOutcome {
    Online {
        config: Value,
        email: Option<String>,
        model_name: Option<String>,
    },
    AuthRequired,
    Offline(String),
}

pub fn is_auth_redirect_or_block(status: reqwest::StatusCode, content_type: &str) -> bool {
    if status.is_redirection() || status == reqwest::StatusCode::UNAUTHORIZED {
        return true;
    }
    if status == reqwest::StatusCode::FORBIDDEN && !content_type.to_lowercase().contains("application/json") {
        return true;
    }
    false
}

/// The Shiel server itself answered "sign in through Cloudflare Access": it runs in Access mode
/// and this address reached it without passing through Cloudflare (typically
/// http://127.0.0.1:8090). No sign-in window can fix that, since Access never sees the request,
/// so the user needs the server's public URL instead. (Through the public URL, Cloudflare's edge
/// redirects to its login page and the server never sends this 403.)
pub fn access_bypass_message(status: reqwest::StatusCode, body: &str) -> Option<String> {
    if status != reqwest::StatusCode::FORBIDDEN
        || !body.trim_start().starts_with("Forbidden: sign in through Cloudflare Access")
    {
        return None;
    }
    Some(format!(
        "{ACCESS_BYPASS_PREFIX}, and this address skips Cloudflare. Connect with the server's \
         public URL instead (for example https://chat.example.com)."
    ))
}

const ACCESS_BYPASS_PREFIX: &str = "This Shiel server only accepts sign-ins through Cloudflare Access";

/// True when a probe error came from [`access_bypass_message`], so callers show it as is.
pub fn is_access_bypass(err: &str) -> bool {
    err.starts_with(ACCESS_BYPASS_PREFIX)
}

pub async fn probe_server(
    client: &reqwest::Client,
    server_url: &str,
    cookie_header: Option<&str>,
) -> ProbeOutcome {
    if server_url.is_empty() {
        return ProbeOutcome::Offline("No server configured.".into());
    }
    let url = format!("{}/api/config", server_url.trim_end_matches('/'));
    let mut req = client.get(&url).header("Cache-Control", "no-store");
    if let Some(c) = cookie_header.filter(|s| !s.is_empty()) {
        req = req.header("Cookie", c);
    }
    let resp = match req.send().await {
        Ok(r) => r,
        Err(e) => return ProbeOutcome::Offline(e.to_string()),
    };
    let status = resp.status();
    let ctype = resp
        .headers()
        .get("content-type")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_string();
    if status == reqwest::StatusCode::FORBIDDEN {
        let body = resp.text().await.unwrap_or_default();
        if let Some(msg) = access_bypass_message(status, &body) {
            return ProbeOutcome::Offline(msg);
        }
        if is_auth_redirect_or_block(status, &ctype) {
            return ProbeOutcome::AuthRequired;
        }
        return ProbeOutcome::Offline(format!("Server returned {status}"));
    }
    if is_auth_redirect_or_block(status, &ctype) {
        return ProbeOutcome::AuthRequired;
    }
    if !status.is_success() {
        return ProbeOutcome::Offline(format!("Server returned {status}"));
    }
    match resp.json::<Value>().await {
        Ok(val) => {
            let email = val
                .get("user")
                .and_then(Value::as_str)
                .map(str::to_string)
                .or_else(|| Some("local".into()));
            let model_name = val.get("model_name").and_then(Value::as_str).map(str::to_string);
            ProbeOutcome::Online {
                config: val,
                email,
                model_name,
            }
        }
        Err(e) => ProbeOutcome::Offline(format!("Invalid config JSON: {e}")),
    }
}

async fn get_json(
    state: &AppState,
    server_url: &str,
    cookie: Option<&str>,
    path: &str,
) -> Result<Option<Value>, String> {
    let url = format!("{}{}", server_url.trim_end_matches('/'), path);
    let mut req = state.http.get(&url).header("Cache-Control", "no-store");
    if let Some(c) = cookie.filter(|s| !s.is_empty()) {
        req = req.header("Cookie", c);
    }
    let resp = req.send().await.map_err(|e| e.to_string())?;
    let status = resp.status();
    let ctype = resp
        .headers()
        .get("content-type")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_string();
    if is_auth_redirect_or_block(status, &ctype) {
        return Err("auth_required".into());
    }
    if status == reqwest::StatusCode::NOT_FOUND
        || status == reqwest::StatusCode::FORBIDDEN
        || status == reqwest::StatusCode::SERVICE_UNAVAILABLE
    {
        return Ok(None);
    }
    if !status.is_success() {
        return Err(format!("HTTP {status} for {path}"));
    }
    let val = resp.json::<Value>().await.map_err(|e| e.to_string())?;
    Ok(Some(val))
}

async fn fetch_blob_if_missing(
    state: &AppState,
    server_url: &str,
    cookie: Option<&str>,
    path: &str,
    max_bytes: usize,
) {
    let db = state.current_db();
    if db.has_blob(path) {
        return;
    }
    let url = format!("{}{}", server_url.trim_end_matches('/'), path);
    let mut req = state.http.get(&url);
    if let Some(c) = cookie.filter(|s| !s.is_empty()) {
        req = req.header("Cookie", c);
    }
    let Ok(resp) = req.send().await else {
        return;
    };
    if !resp.status().is_success() {
        return;
    }
    if let Some(len) = resp.content_length() {
        if len as usize > max_bytes {
            return;
        }
    }
    let mime = resp
        .headers()
        .get("content-type")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("application/octet-stream")
        .split(';')
        .next()
        .unwrap_or("application/octet-stream")
        .trim()
        .to_string();
    if let Ok(bytes) = resp.bytes().await {
        if bytes.len() <= max_bytes {
            db.put_blob(path, &mime, &bytes);
        }
    }
}

async fn flush_outbox(state: &AppState, server_url: &str, cookie: Option<&str>) {
    let db = state.current_db();
    let items = db.list_outbox();
    for item in items {
        let url = format!("{}{}", server_url.trim_end_matches('/'), item.path);
        let method = match item.method.as_str() {
            "PUT" => reqwest::Method::PUT,
            "DELETE" => reqwest::Method::DELETE,
            "POST" => reqwest::Method::POST,
            _ => {
                db.remove_outbox(item.id);
                continue;
            }
        };
        let mut req = state
            .http
            .request(method, &url)
            .header("Sec-Fetch-Site", "same-origin");
        if let Some(c) = cookie.filter(|s| !s.is_empty()) {
            req = req.header("Cookie", c);
        }
        if let Some(body) = &item.body_json {
            req = req
                .header("Content-Type", "application/json")
                .body(body.clone());
        }
        match req.send().await {
            Ok(resp) => {
                let status = resp.status();
                let ctype = resp
                    .headers()
                    .get("content-type")
                    .and_then(|v| v.to_str().ok())
                    .unwrap_or("")
                    .to_string();
                if is_auth_redirect_or_block(status, &ctype) {
                    return;
                }
                if status.is_success() || status == reqwest::StatusCode::NOT_FOUND {
                    if let Ok(val) = resp.json::<Value>().await {
                        // Update rev on chat PUT success
                        if item.method == "PUT" && item.path.starts_with("/api/chats/") {
                            if let (Some(cid), Some(rev)) = (
                                item.path.strip_prefix("/api/chats/"),
                                val.get("rev").and_then(Value::as_i64),
                            ) {
                                if let Some(mut chat) = db.get_chat(cid) {
                                    if let Some(obj) = chat.as_object_mut() {
                                        obj.insert("rev".into(), json!(rev));
                                        let _ = db.upsert_chat(&chat);
                                    }
                                }
                            }
                        }
                    }
                    db.remove_outbox(item.id);
                } else if status == reqwest::StatusCode::CONFLICT {
                    // The server moved on while we were offline. Offline edits win: retry once on
                    // top of the server's revision. Only if that fails too, adopt the server doc
                    // so we don't loop forever.
                    let val = resp.json::<Value>().await.ok();
                    let server_chat = val.as_ref().and_then(|v| v.get("chat")).cloned();
                    let mut retried = false;
                    if item.method == "PUT" && item.path.starts_with("/api/chats/") {
                        if let (Some(sc), Some(body)) = (&server_chat, &item.body_json) {
                            if let (Some(srev), Ok(mut bv)) =
                                (sc.get("rev").and_then(Value::as_i64), serde_json::from_str::<Value>(body))
                            {
                                if let Some(o) = bv.as_object_mut() {
                                    o.insert("rev".into(), json!(srev));
                                    let mut r2 = state
                                        .http
                                        .put(&url)
                                        .header("Sec-Fetch-Site", "same-origin")
                                        .header("Content-Type", "application/json")
                                        .body(bv.to_string());
                                    if let Some(c) = cookie.filter(|s| !s.is_empty()) {
                                        r2 = r2.header("Cookie", c);
                                    }
                                    if let Ok(resp2) = r2.send().await {
                                        if resp2.status().is_success() {
                                            if let Ok(v2) = resp2.json::<Value>().await {
                                                if let (Some(cid), Some(rev)) = (
                                                    item.path.strip_prefix("/api/chats/"),
                                                    v2.get("rev").and_then(Value::as_i64),
                                                ) {
                                                    if let Some(mut chat) = db.get_chat(cid) {
                                                        if let Some(obj) = chat.as_object_mut() {
                                                            obj.insert("rev".into(), json!(rev));
                                                            let _ = db.upsert_chat(&chat);
                                                        }
                                                    }
                                                }
                                            }
                                            retried = true;
                                        } else if resp2.status().is_server_error() {
                                            return;
                                        }
                                    } else {
                                        return;
                                    }
                                }
                            }
                        }
                    }
                    if !retried {
                        if let Some(sc) = &server_chat {
                            let _ = db.upsert_chat(sc);
                        }
                    }
                    db.remove_outbox(item.id);
                } else if status.is_client_error() {
                    db.remove_outbox(item.id);
                } else {
                    return;
                }
            }
            Err(_) => return,
        }
    }
}

pub async fn sync_once(state: Arc<AppState>) {
    let cfg = state.current_config();
    if cfg.server_url.is_empty() {
        if let Ok(mut rt) = state.runtime.write() {
            rt.connected = false;
            rt.syncing = false;
        }
        return;
    }

    {
        let mut rt = state.runtime.write().unwrap();
        if rt.syncing {
            return;
        }
        rt.syncing = true;
    }

    let server_url = cfg.server_url.clone();
    let cookie = cfg.cookie_header.clone();

    match probe_server(&state.http, &server_url, cookie.as_deref()).await {
        ProbeOutcome::AuthRequired => {
            if let Ok(mut rt) = state.runtime.write() {
                rt.connected = false;
                rt.auth_required = true;
                rt.syncing = false;
                rt.last_error = Some("Sign in required to sync with server.".into());
            }
            return;
        }
        ProbeOutcome::Offline(err) => {
            if let Ok(mut rt) = state.runtime.write() {
                rt.connected = false;
                rt.syncing = false;
                rt.last_error = Some(err);
            }
            return;
        }
        ProbeOutcome::Online {
            config,
            email,
            model_name,
        } => {
            if email.is_some() && cfg.account_email != email {
                let _ = state.update_config(|c| c.account_email = email.clone());
            }
            state.current_db().set_kv("config", &config);
            if let Ok(mut rt) = state.runtime.write() {
                rt.connected = true;
                rt.auth_required = false;
                rt.last_error = None;
                rt.model_name = model_name;
            }
        }
    }

    let cookie_ref = cookie.as_deref();

    // 1. Replay queued offline edits first
    flush_outbox(&state, &server_url, cookie_ref).await;

    let db = state.current_db();

    // 2. Settings + memories + proposals + connectors
    if let Ok(Some(settings)) = get_json(&state, &server_url, cookie_ref, "/api/settings").await {
        db.set_kv("settings", &settings);
        let mut profile_ids: Vec<String> = settings
            .get("profiles")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(|p| p.get("id").and_then(Value::as_str).map(str::to_string))
                    .collect()
            })
            .unwrap_or_default();
        if profile_ids.is_empty() {
            profile_ids.push("normal".into());
        }
        for pid in profile_ids {
            let path = format!("/api/profiles/{}/memories", urlencoding_seg(&pid));
            if let Ok(Some(mems)) = get_json(&state, &server_url, cookie_ref, &path).await {
                db.set_memories(&pid, &mems);
            }
        }
    }
    if let Ok(Some(props)) = get_json(&state, &server_url, cookie_ref, "/api/proposals").await {
        db.set_kv("proposals", &props);
    }
    if let Ok(Some(conns)) = get_json(&state, &server_url, cookie_ref, "/api/connectors").await {
        db.set_kv("connectors", &conns);
    }

    // 3. Delta-sync chats + recent attachments
    if let Ok(Some(chats_resp)) = get_json(&state, &server_url, cookie_ref, "/api/chats").await {
        if let Some(arr) = chats_resp.get("chats").and_then(Value::as_array) {
            let local_revs = db.chat_revs();
            let mut keep_ids: HashSet<String> = HashSet::new();
            let mut to_fetch: Vec<String> = Vec::new();
            for meta in arr {
                let Some(id) = meta.get("id").and_then(Value::as_str) else {
                    continue;
                };
                let remote_rev = meta.get("rev").and_then(Value::as_i64).unwrap_or(0);
                keep_ids.insert(id.to_string());
                match local_revs.get(id) {
                    Some(&local_rev) if local_rev >= remote_rev => {}
                    _ => to_fetch.push(id.to_string()),
                }
            }
            for cid in to_fetch {
                let path = format!("/api/chats/{}", urlencoding_seg(&cid));
                if let Ok(Some(doc)) = get_json(&state, &server_url, cookie_ref, &path).await {
                    let _ = db.upsert_chat(&doc);
                }
            }
            // Don't prune chats that have pending outbox writes
            for o in db.list_outbox() {
                if let Some(cid) = o.path.strip_prefix("/api/chats/") {
                    keep_ids.insert(cid.to_string());
                }
            }
            db.prune_chats(&keep_ids);

            // Prefetch attachments from the most recent chats
            let mut recent_ids: Vec<String> = arr
                .iter()
                .filter_map(|m| m.get("id").and_then(Value::as_str).map(str::to_string))
                .take(PREFETCH_CHAT_LIMIT)
                .collect();
            for cid in recent_ids.drain(..) {
                if let Some(doc) = db.get_chat(&cid) {
                    for fid in extract_chat_file_ids(&doc) {
                        let fpath = format!("/api/files/{}", urlencoding_seg(&fid));
                        fetch_blob_if_missing(&state, &server_url, cookie_ref, &fpath, MAX_PREFETCH_FILE_BYTES).await;
                    }
                }
            }
        }
    }

    // 4. Delta-sync Code mode status, sessions, and full work history frames
    if let Ok(Some(code_status)) = get_json(&state, &server_url, cookie_ref, "/api/code/status").await {
        db.set_kv("code_status", &code_status);
        if let Ok(Some(sess_resp)) =
            get_json(&state, &server_url, cookie_ref, "/api/code/sessions?project=all").await
        {
            if let Some(sessions) = sess_resp.get("sessions").and_then(Value::as_array) {
                let mut keep_sessions: HashSet<String> = HashSet::new();
                for s in sessions {
                    if let Some(sid) = s.get("id").and_then(Value::as_str) {
                        keep_sessions.insert(sid.to_string());
                    }
                }
                // Sessions deleted on the server (another device, an admin) leave the mirror too.
                db.prune_code_sessions(&keep_sessions);
                for s in sessions {
                    let Some(sid) = s.get("id").and_then(Value::as_str) else {
                        continue;
                    };
                    let project = s.get("project").and_then(Value::as_str).unwrap_or("");
                    let remote_updated = s
                        .get("updatedAt")
                        .and_then(Value::as_str)
                        .map(str::to_string)
                        .or_else(|| s.get("updatedAt").and_then(Value::as_i64).map(|v| v.to_string()));
                    let prev = db.code_session_sync_state(sid);
                    db.upsert_code_session_meta(s);

                    let needs_history = match &prev {
                        None => true,
                        Some((old_upd, _, last_n)) => *last_n == 0 || *old_upd != remote_updated,
                    };
                    if needs_history {
                        let (from_n, epoch) = prev
                            .map(|(_, ep, n)| (n, ep.unwrap_or_default()))
                            .unwrap_or((0, String::new()));
                        let path = format!(
                            "/api/code/sessions/{}/history?project={}&from={}&epoch={}",
                            urlencoding_seg(sid),
                            urlencoding_seg(project),
                            from_n,
                            urlencoding_seg(&epoch)
                        );
                        if let Ok(Some(hist)) = get_json(&state, &server_url, cookie_ref, &path).await {
                            let state_obj = hist.get("state").cloned().unwrap_or_else(|| json!({"id": sid}));
                            let frames = hist
                                .get("frames")
                                .and_then(Value::as_array)
                                .cloned()
                                .unwrap_or_default();
                            let reset = hist.get("reset").and_then(Value::as_bool).unwrap_or(false);
                            let _ = db.save_code_history(sid, &state_obj, &frames, reset);
                        }
                    }
                }
            }
        }
    }

    // 5. Delta-sync Image Gallery metadata + .webp thumbnails
    if let Ok(Some(img_cfg)) = get_json(&state, &server_url, cookie_ref, "/api/image/config").await {
        db.set_kv("image_config", &img_cfg);
        if let Ok(Some(gal)) = get_json(&state, &server_url, cookie_ref, "/api/image/gallery?limit=120").await {
            if let Some(items) = gal.get("items").and_then(Value::as_array) {
                db.upsert_gallery_items(items);
                let keep_gallery: HashSet<String> = items
                    .iter()
                    .filter_map(|i| i.get("id").and_then(Value::as_str).map(str::to_string))
                    .collect();
                let more = gal.get("more").and_then(Value::as_bool).unwrap_or(false);
                let min_created = items
                    .iter()
                    .filter_map(|i| i.get("created").and_then(Value::as_f64))
                    .fold(None, |m: Option<f64>, c| Some(m.map_or(c, |x| x.min(c))));
                // A cut-short page only covers rows as new as its oldest item.
                if !more {
                    db.prune_gallery(&keep_gallery, None);
                } else if min_created.is_some() {
                    db.prune_gallery(&keep_gallery, min_created);
                }
                for it in items.iter().take(PREFETCH_GALLERY_THUMBS) {
                    if let Some(id) = it.get("id").and_then(Value::as_str) {
                        let thumb_path = format!("/api/image/files/{}.webp", urlencoding_seg(id));
                        fetch_blob_if_missing(&state, &server_url, cookie_ref, &thumb_path, 4 * 1024 * 1024).await;
                    }
                }
            }
        }
    }

    let _ = state.update_config(|c| c.last_sync_at = Some(now_ms()));
    if let Ok(mut rt) = state.runtime.write() {
        rt.syncing = false;
    }
}

pub fn spawn_background_loops(state: Arc<AppState>) {
    // Background delta-sync loop
    let sync_state = state.clone();
    tokio::spawn(async move {
        // Brief startup pause so main window renders first
        tokio::time::sleep(Duration::from_millis(600)).await;
        loop {
            sync_once(sync_state.clone()).await;
            let secs = sync_state.current_config().sync_interval_secs.max(30);
            tokio::select! {
                _ = tokio::time::sleep(Duration::from_secs(secs)) => {}
                _ = sync_state.sync_notify.notified() => {}
            }
        }
    });

    // Background native notification watcher via /api/activity?v=N
    let act_state = state.clone();
    tokio::spawn(async move {
        let mut version: i64 = -1;
        let mut prev_states: HashMap<String, String> = HashMap::new();
        let mut primed = false;

        loop {
            let cfg = act_state.current_config();
            let rt = act_state.current_runtime();
            if cfg.server_url.is_empty() || !rt.connected || rt.auth_required {
                tokio::time::sleep(Duration::from_secs(10)).await;
                continue;
            }
            let url = format!("{}/api/activity?v={}", cfg.server_url.trim_end_matches('/'), version);
            let mut req = act_state.http_stream.get(&url).timeout(Duration::from_secs(40));
            if let Some(c) = cfg.cookie_header.as_deref().filter(|s| !s.is_empty()) {
                req = req.header("Cookie", c);
            }
            match req.send().await {
                Ok(resp) if resp.status().is_success() => {
                    if let Ok(data) = resp.json::<Value>().await {
                        if let Some(v) = data.get("v").and_then(Value::as_i64) {
                            version = v;
                        }
                        if let Some(items) = data.get("items").and_then(Value::as_array) {
                            let mut next_states = HashMap::new();
                            let mut should_sync = false;
                            for it in items {
                                let Some(key) = it.get("key").and_then(Value::as_str) else {
                                    continue;
                                };
                                let st = it.get("state").and_then(Value::as_str).unwrap_or("");
                                let seen = it.get("seen").and_then(Value::as_bool).unwrap_or(false);
                                next_states.insert(key.to_string(), st.to_string());

                                let changed = prev_states.get(key).map(|s| s.as_str()) != Some(st);
                                if primed && changed && !seen && matches!(st, "waiting" | "done" | "error") {
                                    if matches!(st, "done" | "error") {
                                        should_sync = true;
                                    }
                                    maybe_notify(&act_state, it, st);
                                }
                            }
                            prev_states = next_states;
                            primed = true;
                            if should_sync {
                                act_state.trigger_sync();
                            }
                        }
                    }
                }
                _ => {
                    tokio::time::sleep(Duration::from_secs(8)).await;
                }
            }
        }
    });
}

fn maybe_notify(state: &AppState, item: &Value, status: &str) {
    let Some(app) = state.app_handle() else {
        return;
    };
    // Skip OS notification if the main window is currently focused
    if let Some(win) = tauri::Manager::get_webview_window(&app, "main") {
        if win.is_focused().unwrap_or(false) {
            return;
        }
    }
    let title = item
        .get("title")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or("Shiel");
    let body = match status {
        "waiting" => "Needs your approval to continue.",
        "done" => "Finished.",
        "error" => "Stopped with an error.",
        _ => return,
    };
    let _ = app.notification().builder().title(title).body(body).show();
}

fn extract_chat_file_ids(doc: &Value) -> Vec<String> {
    let mut ids = Vec::new();
    let mut stack: Vec<&Vec<Value>> = Vec::new();
    if let Some(msgs) = doc.get("messages").and_then(Value::as_array) {
        stack.push(msgs);
    }
    while let Some(list) = stack.pop() {
        for m in list {
            if let Some(files) = m.get("files").and_then(Value::as_array) {
                for f in files {
                    if let Some(id) = f.get("id").and_then(Value::as_str) {
                        ids.push(id.to_string());
                    }
                }
            }
            if let Some(alts) = m.get("alts").and_then(Value::as_array) {
                for a in alts {
                    if let Some(tail) = a.get("tail").and_then(Value::as_array) {
                        stack.push(tail);
                    }
                }
            }
        }
    }
    ids
}

fn urlencoding_seg(s: &str) -> String {
    url::form_urlencoded::byte_serialize(s.as_bytes()).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use reqwest::StatusCode;

    #[test]
    fn access_bypass_detected_from_server_403() {
        let msg = access_bypass_message(StatusCode::FORBIDDEN, "Forbidden: sign in through Cloudflare Access.\n")
            .expect("should detect");
        assert!(is_access_bypass(&msg));
        assert!(msg.contains("public URL"));
    }

    #[test]
    fn other_403s_are_not_access_bypass() {
        assert!(access_bypass_message(StatusCode::FORBIDDEN, "Forbidden: this sign-in has no email address.\n").is_none());
        assert!(access_bypass_message(StatusCode::FORBIDDEN, "<html>Access denied</html>").is_none());
        assert!(access_bypass_message(StatusCode::UNAUTHORIZED, "Forbidden: sign in through Cloudflare Access.").is_none());
        assert!(!is_access_bypass("Server returned 403 Forbidden"));
    }
}
