use crate::config::DesktopConfig;
use crate::state::AppState;
use crate::sync::{self, is_auth_redirect_or_block, ProbeOutcome};
use axum::body::Body;
use axum::extract::{Query, Request, State};
use axum::http::{header, HeaderMap, HeaderName, HeaderValue, Method, StatusCode};
use axum::response::{IntoResponse, Redirect, Response};
use axum::routing::{any, get, post};
use axum::{Json, Router};
use bytes::Bytes;
use futures_util::StreamExt;
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use tokio::net::TcpListener;

// lockdown.* make the window behave like an app: no UI text selection, no browser context menu.
const DESKTOP_CSS: &str = concat!(include_str!("../../ui/desktop.css"), "\n", include_str!("../../ui/lockdown.css"), "\n", include_str!("../../ui/updater.css"));
const DESKTOP_JS: &str = concat!(include_str!("../../ui/desktop.js"), "\n;\n", include_str!("../../ui/lockdown.js"), "\n;\n", include_str!("../../ui/updater.js"));
const PREFERRED_PORT: u16 = 18490;
const COOKIE_NAME: &str = "shiel_desktop";

/// Same sandbox the server puts on /api/files and /api/img, so a cached file or image opened as a
/// page cannot run script in the gateway origin.
const OFFLINE_BLOB_CSP: &str = "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; plugin-types application/pdf";
const CSP_HEADER: &str = "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; \
    style-src 'self' 'unsafe-inline'; font-src 'self' data:; script-src 'self'; \
    connect-src 'self' ipc: http://ipc.localhost https://ipc.localhost; \
    frame-src https://www.youtube-nocookie.com https://player.vimeo.com; \
    frame-ancestors 'none'; base-uri 'none'; form-action 'none'";

pub fn build_router(state: Arc<AppState>) -> Router {
    Router::new()
        .merge(crate::terminal::routes())
        .merge(crate::updater::routes())
        .merge(crate::server_update::routes())
        .route("/_desktop/desktop.css", get(serve_desktop_css))
        .route("/_desktop/desktop.js", get(serve_desktop_js))
        .route("/_desktop/status", get(desktop_status))
        .route("/_desktop/connect", post(desktop_connect))
        .route("/_desktop/auth", post(desktop_auth))
        .route("/_desktop/sync", post(desktop_sync))
        .route("/_desktop/search", get(desktop_search))
        .route("/_desktop/prefs", post(desktop_prefs))
        .route("/_desktop/cache/clear", post(desktop_clear_cache))
        .route("/_desktop/open-external", post(desktop_open_external))
        .route("/_desktop/pick-folder", post(desktop_pick_folder))
        .route("/_desktop/local-code-start", post(desktop_local_code_start))
        .route("/_desktop/local-code/{*rest}", any(handle_local_code))
        .route("/_desktop/setup/status", get(desktop_setup_status))
        .route("/_desktop/setup/stream", get(desktop_setup_stream))
        .route("/_desktop/setup/launch", post(desktop_setup_launch))
        .route("/_desktop/setup/stop", post(desktop_setup_stop))
        .route("/_desktop/setup/complete", post(desktop_setup_complete))
        .route("/api/setup/{*rest}", any(handle_setup_api))
        .route("/api/{*rest}", any(handle_api))
        .fallback(any(handle_static))
        .with_state(state)
}

pub async fn start_server(state: Arc<AppState>) -> Result<u16, String> {
    let listener = match TcpListener::bind(("127.0.0.1", PREFERRED_PORT)).await {
        Ok(l) => l,
        Err(_) => TcpListener::bind(("127.0.0.1", 0))
            .await
            .map_err(|e| format!("bind loopback gateway: {e}"))?,
    };
    let port = listener
        .local_addr()
        .map_err(|e| format!("local_addr: {e}"))?
        .port();
    let app = build_router(state);
    tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });
    Ok(port)
}

// ------------------------------------------------------------ Auth Cookie Guard

pub(crate) fn is_authorized(state: &AppState, headers: &HeaderMap) -> bool {
    let Some(raw) = headers.get(header::COOKIE).and_then(|v| v.to_str().ok()) else {
        return false;
    };
    for part in raw.split(';') {
        let trimmed = part.trim();
        if let Some((k, v)) = trimmed.split_once('=') {
            if k.trim() == COOKIE_NAME && v.trim() == state.auth_token {
                return true;
            }
        }
    }
    false
}

fn forbidden() -> Response {
    (StatusCode::FORBIDDEN, "Forbidden").into_response()
}

// ------------------------------------------------------------ /_desktop/* endpoints

async fn desktop_local_code_start(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) || headers.get("x-shiel-local-code").and_then(|v| v.to_str().ok()) != Some("1") {
        return forbidden();
    }
    if let Some(origin) = headers.get(header::ORIGIN) {
        let expected = headers.get(header::HOST).and_then(|h| h.to_str().ok()).map(|h| format!("http://{h}"));
        if origin.to_str().ok() != expected.as_deref() { return forbidden(); }
    }
    let Some((namespace, identity)) = state.current_config().local_code_identity() else {
        return (StatusCode::SERVICE_UNAVAILABLE, Json(json!({"error":"Sign in before starting local Code."}))).into_response();
    };
    if state.local_code.endpoint_for(&identity).is_some() { return Json(json!({"ok":true})).into_response(); }
    let Some(plan) = state.setup.plan_launch() else {
        return (StatusCode::SERVICE_UNAVAILABLE, Json(json!({"error":"Install Shiel on this computer to use local Code."}))).into_response();
    };
    let creds = match crate::model_credentials::discover(&state).await {
        Ok(c) => c,
        Err(e) => return (StatusCode::SERVICE_UNAVAILABLE, Json(json!({"error":e}))).into_response(),
    };
    if state.current_config().local_code_identity().as_ref() != Some(&(namespace.clone(), identity.clone())) {
        return (StatusCode::CONFLICT, Json(json!({"error":"Account changed while starting local Code. Try again."}))).into_response();
    }
    let started_state = state.clone();
    let started_identity = identity.clone();
    let result = tokio::task::spawn_blocking(move || started_state.local_code.start(&plan.app_dir, &namespace, &identity, &creds.url, &creds.key, &creds.model)).await;
    if state.current_config().local_code_identity().map(|(_, id)| id) != Some(started_identity.clone()) {
        state.local_code.stop_if_identity(&started_identity);
        return (StatusCode::CONFLICT, Json(json!({"error":"Account changed while starting local Code. Try again."}))).into_response();
    }
    match result {
        Ok(Ok(_)) => Json(json!({"ok":true})).into_response(),
        Ok(Err(e)) => (StatusCode::SERVICE_UNAVAILABLE, Json(json!({"error":e}))).into_response(),
        Err(_) => (StatusCode::SERVICE_UNAVAILABLE, Json(json!({"error":"Could not start local Code."}))).into_response(),
    }
}

/// Proxy only Code requests to the managed desktop process. Never use the configured
/// server or offline mirror when the local process is unavailable.
async fn handle_local_code(State(state): State<Arc<AppState>>, req: Request) -> Response {
    if !is_authorized(&state, req.headers()) { return forbidden(); }
    if let Some(origin) = req.headers().get(header::ORIGIN) {
        let expected = req.headers().get(header::HOST).and_then(|h| h.to_str().ok())
            .map(|host| format!("http://{host}"));
        if origin.to_str().ok() != expected.as_deref() { return forbidden(); }
    }
    let Some((_, identity)) = state.current_config().local_code_identity() else { return forbidden(); };
    let Some((port, token)) = state.local_code.endpoint_for(&identity) else {
        return (StatusCode::SERVICE_UNAVAILABLE, Json(json!({"error":"Local Code is unavailable. Start the local Code service and try again."}))).into_response();
    };
    let path = req.uri().path_and_query().map(|v| v.as_str()).unwrap_or("");
    let Some(rest) = path.strip_prefix("/_desktop/local-code/") else { return StatusCode::NOT_FOUND.into_response(); };
    let url = format!("http://127.0.0.1:{port}/api/code/{rest}");
    let method = req.method().clone();
    let headers = req.headers().clone();
    let body = match axum::body::to_bytes(req.into_body(), 48 * 1024 * 1024).await {
        Ok(b) => b,
        Err(_) => return StatusCode::PAYLOAD_TOO_LARGE.into_response(),
    };
    let mut request = state.http_stream.request(method, url).bearer_auth(token).header("Sec-Fetch-Site", "same-origin");
    for name in ["content-type", "x-file-name", "x-code-project", "accept", "last-event-id"] {
        if let Some(value) = headers.get(name) { request = request.header(name, value); }
    }
    if !body.is_empty() { request = request.body(body); }
    let response = match request.send().await {
        Ok(r) => r,
        Err(_) => return (StatusCode::SERVICE_UNAVAILABLE, Json(json!({"error":"Local Code stopped responding. Nothing was sent to the Shiel server."}))).into_response(),
    };
    let mut result = Response::builder().status(response.status());
    for name in [header::CONTENT_TYPE, header::CACHE_CONTROL] {
        if let Some(value) = response.headers().get(&name) { result = result.header(name, value); }
    }
    result.body(Body::from_stream(response.bytes_stream())).unwrap_or_else(|_| StatusCode::BAD_GATEWAY.into_response())
}

async fn serve_desktop_css(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    (
        [(header::CONTENT_TYPE, "text/css; charset=utf-8"), (header::CACHE_CONTROL, "no-store")],
        DESKTOP_CSS,
    )
        .into_response()
}

async fn serve_desktop_js(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    (
        [
            (header::CONTENT_TYPE, "application/javascript; charset=utf-8"),
            (header::CACHE_CONTROL, "no-store"),
        ],
        DESKTOP_JS,
    )
        .into_response()
}

async fn desktop_status(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    let cfg = state.current_config();
    let rt = state.current_runtime();
    let stats = state.current_db().stats();
    Json(json!({
        "server_url": cfg.server_url,
        "account_email": cfg.account_email,
        "connected": rt.connected,
        "auth_required": rt.auth_required,
        "syncing": rt.syncing,
        "last_error": rt.last_error,
        "model_name": rt.model_name,
        "last_sync_at": cfg.last_sync_at,
        "blob_cache_mb": cfg.blob_cache_mb,
        "stats": stats,
        "platform": std::env::consts::OS,
    }))
    .into_response()
}

#[derive(Deserialize)]
struct ConnectBody {
    server_url: String,
}

async fn desktop_connect(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(body): Json<ConnectBody>,
) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    let normalized = match DesktopConfig::normalize_url(&body.server_url) {
        Ok(u) => u,
        Err(e) => return (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    };
    let prev_cfg = state.current_config();
    let cookie = if prev_cfg.server_url == normalized {
        prev_cfg.cookie_header.clone()
    } else {
        None
    };

    match sync::probe_server(&state.http, &normalized, cookie.as_deref()).await {
        ProbeOutcome::Online {
            config,
            email,
            model_name,
        } => {
            if let Err(e) = state.update_config(|c| {
                c.server_url = normalized.clone();
                c.account_email = email.clone();
                c.cookie_header = cookie.clone();
            }) {
                return (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error": e}))).into_response();
            }
            state.current_db().set_kv("config", &config);
            if let Ok(mut rt) = state.runtime.write() {
                rt.connected = true;
                rt.auth_required = false;
                rt.last_error = None;
                rt.model_name = model_name.clone();
            }
            state.trigger_sync();
            // Connected to an existing server: a pre-warmed (never opened) wizard isn't needed.
            state.setup.stop_if_prewarmed();
            Json(json!({
                "ok": true,
                "server_url": normalized,
                "requires_auth": false,
                "account_email": email,
                "model_name": model_name,
            }))
            .into_response()
        }
        ProbeOutcome::AuthRequired => {
            let _ = state.update_config(|c| {
                c.server_url = normalized.clone();
                c.cookie_header = None;
            });
            if let Ok(mut rt) = state.runtime.write() {
                rt.connected = false;
                rt.auth_required = true;
                rt.last_error = Some("Sign-in required.".into());
            }
            let opened = crate::open_auth_window(state.clone(), &normalized).is_ok();
            Json(json!({
                "ok": false,
                "server_url": normalized,
                "requires_auth": true,
                "auth_window_opened": opened,
            }))
            .into_response()
        }
        ProbeOutcome::Offline(err) => {
            let _ = state.update_config(|c| {
                if c.server_url != normalized {
                    // New origin: the old account and session cookie are not valid for it.
                    c.account_email = None;
                    c.cookie_header = None;
                }
                c.server_url = normalized.clone();
            });
            if let Ok(mut rt) = state.runtime.write() {
                rt.connected = false;
                rt.auth_required = false;
                rt.last_error = Some(err.clone());
            }
            (
                StatusCode::BAD_GATEWAY,
                Json(json!({
                    "ok": false,
                    "server_url": normalized,
                    "offline": true,
                    "error": if sync::is_access_bypass(&err) {
                        err.clone()
                    } else {
                        format!("Couldn't reach {normalized}. Saved for offline viewing — check the address or reconnect later.")
                    },
                    "detail": err,
                })),
            )
                .into_response()
        }
    }
}

async fn desktop_auth(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    let url = state.current_config().server_url;
    if url.is_empty() {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "Set a server URL first."}))).into_response();
    }
    match crate::open_auth_window(state.clone(), &url) {
        Ok(()) => Json(json!({"ok": true})).into_response(),
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error": e}))).into_response(),
    }
}

async fn desktop_sync(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    let st = state.clone();
    tokio::spawn(async move {
        sync::sync_once(st).await;
    });
    Json(json!({"ok": true})).into_response()
}

#[derive(Deserialize)]
struct SearchQuery {
    q: Option<String>,
    limit: Option<usize>,
}

async fn desktop_search(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Query(q): Query<SearchQuery>,
) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    let hits = state
        .current_db()
        .search_all(q.q.as_deref().unwrap_or(""), q.limit.unwrap_or(24).clamp(1, 50));
    Json(json!({ "hits": hits })).into_response()
}

#[derive(Deserialize)]
struct PrefsBody {
    blob_cache_mb: Option<u64>,
    sync_interval_secs: Option<u64>,
}

async fn desktop_prefs(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(body): Json<PrefsBody>,
) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    match state.update_config(|c| {
        if let Some(mb) = body.blob_cache_mb {
            c.blob_cache_mb = mb.clamp(64, 32768);
        }
        if let Some(secs) = body.sync_interval_secs {
            c.sync_interval_secs = secs.clamp(30, 3600);
        }
    }) {
        Ok(cfg) => Json(json!({
            "ok": true,
            "blob_cache_mb": cfg.blob_cache_mb,
            "sync_interval_secs": cfg.sync_interval_secs
        }))
        .into_response(),
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error": e}))).into_response(),
    }
}

async fn desktop_clear_cache(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    state.current_db().clear_blobs();
    Json(json!({"ok": true, "stats": state.current_db().stats()})).into_response()
}

#[derive(Deserialize)]
struct OpenExternalBody {
    url: String,
}

async fn desktop_open_external(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(body): Json<OpenExternalBody>,
) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    let Ok(parsed) = url::Url::parse(&body.url) else {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "Invalid URL"}))).into_response();
    };
    if parsed.scheme() != "http" && parsed.scheme() != "https" {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "Only http/https URLs are allowed"})))
            .into_response();
    }
    if let Some(app) = state.app_handle() {
        let _ = tauri_plugin_opener::OpenerExt::opener(&app).open_url(parsed.as_str(), None::<&str>);
    }
    Json(json!({"ok": true})).into_response()
}

/// Shows the system's folder chooser and returns the folder picked (`path` is null when the
/// dialog was cancelled), plus this computer's name so the page can tell whether Code mode's
/// server is this same machine. The folder itself is added through the normal Code projects API.
async fn desktop_pick_folder(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    let picked = tokio::task::spawn_blocking(pick_folder_blocking)
        .await
        .unwrap_or_else(|_| Err("The folder chooser stopped unexpectedly.".to_string()));
    match picked {
        Ok(path) => Json(json!({"path": path, "hostname": local_hostname()})).into_response(),
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error": e}))).into_response(),
    }
}

fn local_hostname() -> String {
    std::process::Command::new("hostname")
        .output()
        .ok()
        .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
        .unwrap_or_default()
}

fn clean_picked_path(raw: &[u8]) -> Option<String> {
    let text = String::from_utf8_lossy(raw).trim().to_string();
    let trimmed = if text.len() > 1 { text.trim_end_matches('/') } else { text.as_str() };
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

#[cfg(target_os = "macos")]
fn pick_folder_blocking() -> Result<Option<String>, String> {
    let out = std::process::Command::new("osascript")
        .args([
            "-e",
            "tell me to activate",
            "-e",
            "POSIX path of (choose folder with prompt \"Choose a folder for Shiel to work in\")",
        ])
        .output()
        .map_err(|e| format!("Couldn't open the folder chooser: {e}"))?;
    if out.status.success() {
        return Ok(clean_picked_path(&out.stdout));
    }
    let err = String::from_utf8_lossy(&out.stderr);
    if err.contains("-128") || err.to_lowercase().contains("cancel") {
        return Ok(None);
    }
    Err(format!("The folder chooser failed: {}", err.trim()))
}

#[cfg(not(target_os = "macos"))]
fn pick_folder_blocking() -> Result<Option<String>, String> {
    use std::process::Command;
    let attempts: [(&str, &[&str]); 2] = [
        ("zenity", &["--file-selection", "--directory", "--title=Choose a folder for Shiel to work in"]),
        ("kdialog", &["--getexistingdirectory", ".", "--title", "Choose a folder for Shiel to work in"]),
    ];
    for (bin, args) in attempts {
        match Command::new(bin).args(args).output() {
            Ok(out) if out.status.success() => return Ok(clean_picked_path(&out.stdout)),
            Ok(_) => return Ok(None), // cancelled
            Err(_) => continue,       // not installed: try the next one
        }
    }
    Err("No folder chooser found. Install zenity or kdialog, or add the folder in Settings → Code.".to_string())
}

// ------------------------------------------------------------ /_desktop/setup/* & /api/setup/*

async fn desktop_setup_status(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    let _ = state.setup.endpoint(); // refresh child liveness
    let snap = state.setup.snapshot();
    let local_running = matches!(
        sync::probe_server(&state.http, "http://127.0.0.1:8090", None).await,
        ProbeOutcome::Online { .. }
    );
    Json(json!({
        "phase": snap.phase,
        "message": snap.message,
        "error": snap.error,
        "ready": snap.ready,
        "port": snap.port,
        "logs": snap.logs,
        "runtime": snap.runtime,
        "runtime_message": snap.runtime_message,
        "runtime_error": snap.runtime_error,
        "local_running": local_running,
    }))
    .into_response()
}

/// Server-Sent Events: pushes the setup snapshot JSON whenever it changes (SetupManager bumps a
/// `watch` version on every mutation), with keep-alive comments; ends once Ready/Error is reached
/// or the client disconnects (axum drops the stream).
async fn desktop_setup_stream(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    let setup = state.setup.clone();
    let mut rx = setup.subscribe();
    let stream = async_stream::stream! {
        loop {
            rx.borrow_and_update();
            let _ = setup.endpoint(); // refresh child liveness (may flip to Idle)
            let snap = setup.snapshot();
            let done = matches!(snap.phase, crate::setup::SetupPhase::Ready | crate::setup::SetupPhase::Error);
            let body = serde_json::to_string(&snap).unwrap_or_else(|_| "{}".into());
            yield Ok::<Bytes, std::io::Error>(Bytes::from(format!("data: {body}\n\n")));
            if done {
                break;
            }
            loop {
                match tokio::time::timeout(Duration::from_secs(15), rx.changed()).await {
                    Ok(Ok(())) => break,
                    Ok(Err(_)) => return,
                    Err(_) => yield Ok(Bytes::from_static(b": keep-alive\n\n")),
                }
            }
        }
    };
    Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, "text/event-stream")
        .header(header::CACHE_CONTROL, "no-cache, no-transform")
        .body(Body::from_stream(stream))
        .unwrap()
}

async fn desktop_setup_launch(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    let snap = state.setup.launch();
    Json(snap).into_response()
}

async fn desktop_setup_stop(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    state.setup.stop();
    Json(json!({"ok": true})).into_response()
}

#[derive(Deserialize, Default)]
struct SetupCompleteBody {
    server_url: Option<String>,
    /// Preferred: where the finished local setup is listening. Must be loopback http.
    url: Option<String>,
}

/// True for `http://127.0.0.1[:port]`, `http://localhost[:port]` or `http://[::1][:port]`.
fn is_loopback_http_url(raw: &str) -> bool {
    match url::Url::parse(raw.trim()) {
        Ok(u) => {
            u.scheme() == "http"
                && match u.host() {
                    Some(url::Host::Domain(d)) => d.eq_ignore_ascii_case("localhost"),
                    Some(url::Host::Ipv4(ip)) => ip.is_loopback(),
                    Some(url::Host::Ipv6(ip)) => ip.is_loopback(),
                    None => false,
                }
        }
        Err(_) => false,
    }
}

async fn desktop_setup_complete(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    body: Option<Json<SetupCompleteBody>>,
) -> Response {
    if !is_authorized(&state, &headers) {
        return forbidden();
    }
    state.setup.stop();
    let body = body.map(|b| b.0).unwrap_or_default();
    if let Some(u) = body.url.as_deref().filter(|s| !s.trim().is_empty()) {
        if !is_loopback_http_url(u) {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({"error": "url must be a loopback http address"})),
            )
                .into_response();
        }
    }
    let raw_url = body
        .url
        .filter(|s| !s.trim().is_empty())
        .or(body.server_url.filter(|s| !s.trim().is_empty()))
        .unwrap_or_else(|| "http://127.0.0.1:8090".to_string());
    let normalized = DesktopConfig::normalize_url(&raw_url).unwrap_or_else(|_| "http://127.0.0.1:8090".to_string());

    // The local server may still be starting: retry for up to ~30 s before connecting anyway.
    let mut outcome = sync::probe_server(&state.http, &normalized, None).await;
    for _ in 0..14 {
        // AuthRequired means the server is up and only needs a sign-in: no point waiting.
        if matches!(outcome, ProbeOutcome::Online { .. } | ProbeOutcome::AuthRequired) {
            break;
        }
        tokio::time::sleep(Duration::from_secs(2)).await;
        outcome = sync::probe_server(&state.http, &normalized, None).await;
    }

    match outcome {
        ProbeOutcome::Online {
            config,
            email,
            model_name,
        } => {
            let _ = state.update_config(|c| {
                c.server_url = normalized.clone();
                c.account_email = email.clone();
                c.cookie_header = None;
            });
            state.current_db().set_kv("config", &config);
            if let Ok(mut rt) = state.runtime.write() {
                rt.connected = true;
                rt.auth_required = false;
                rt.last_error = None;
                rt.model_name = model_name;
            }
            state.trigger_sync();
            Json(json!({"ok": true, "connected": true, "server_url": normalized})).into_response()
        }
        ProbeOutcome::AuthRequired => {
            let _ = state.update_config(|c| {
                c.server_url = normalized.clone();
                c.cookie_header = None;
            });
            if let Ok(mut rt) = state.runtime.write() {
                rt.connected = false;
                rt.auth_required = true;
                rt.last_error = Some("Sign-in required.".into());
            }
            let opened = crate::open_auth_window(state.clone(), &normalized).is_ok();
            state.trigger_sync();
            Json(json!({
                "ok": true,
                "connected": false,
                "requires_auth": true,
                "auth_window_opened": opened,
                "server_url": normalized,
            }))
            .into_response()
        }
        _ => {
            let _ = state.update_config(|c| {
                if c.server_url != normalized {
                    c.account_email = None;
                    c.cookie_header = None;
                }
                c.server_url = normalized.clone();
            });
            if let Ok(mut rt) = state.runtime.write() {
                rt.last_error = Some("Shiel is still starting. This can take a minute.".into());
            }
            state.trigger_sync();
            // The service can take longer than the wait above to start listening (a systemd user
            // unit, or a cold first import). Keep nudging the sync loop, which probes the server, so
            // the app connects the moment it answers instead of at the next 30 s+ sync tick.
            let watch_state = state.clone();
            let watch_url = normalized.clone();
            tokio::spawn(async move {
                for _ in 0..100 {
                    tokio::time::sleep(Duration::from_secs(3)).await;
                    if watch_state.current_config().server_url != watch_url || watch_state.current_runtime().connected {
                        return;
                    }
                    watch_state.trigger_sync();
                }
            });
            Json(json!({"ok": true, "connected": false, "starting": true, "server_url": normalized})).into_response()
        }
    }
}

async fn handle_setup_api(State(state): State<Arc<AppState>>, req: Request) -> Response {
    if !is_authorized(&state, req.headers()) {
        return forbidden();
    }
    let Some((port, token)) = state.setup.endpoint() else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({"error": "Setup wizard backend is not running yet."})),
        )
            .into_response();
    };

    let method = req.method().clone();
    let pq = req
        .uri()
        .path_and_query()
        .map(|p| p.as_str().to_string())
        .unwrap_or_else(|| req.uri().path().to_string());
    let target = format!("http://127.0.0.1:{port}{pq}");
    let is_sse = req.uri().path() == "/api/setup/events";
    let content_type = req.headers().get(header::CONTENT_TYPE).cloned();

    let body_bytes = match axum::body::to_bytes(req.into_body(), 4 * 1024 * 1024).await {
        Ok(b) => b,
        Err(_) => return StatusCode::PAYLOAD_TOO_LARGE.into_response(),
    };

    let client = if is_sse { &state.http_stream } else { &state.http };
    let mut rb = client
        .request(method, &target)
        .header("X-Setup-Token", token);
    if let Some(ct) = content_type {
        rb = rb.header(header::CONTENT_TYPE, ct);
    }
    if !body_bytes.is_empty() {
        rb = rb.body(body_bytes);
    }

    let upstream = match rb.send().await {
        Ok(r) => r,
        Err(e) => {
            return (
                StatusCode::BAD_GATEWAY,
                Json(json!({"error": format!("Setup backend error: {e}")})),
            )
                .into_response();
        }
    };

    let status = upstream.status();
    let ct = upstream
        .headers()
        .get(header::CONTENT_TYPE)
        .cloned()
        .unwrap_or_else(|| HeaderValue::from_static("application/json"));

    if is_sse {
        let stream = upstream.bytes_stream();
        return Response::builder()
            .status(status)
            .header(header::CONTENT_TYPE, "text/event-stream")
            .header(header::CACHE_CONTROL, "no-cache, no-transform")
            .body(Body::from_stream(stream))
            .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
    }

    match upstream.bytes().await {
        Ok(bytes) => Response::builder()
            .status(status)
            .header(header::CONTENT_TYPE, ct)
            .header(header::CACHE_CONTROL, "no-store")
            .body(Body::from(bytes))
            .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response()),
        Err(e) => (
            StatusCode::BAD_GATEWAY,
            Json(json!({"error": format!("Setup response error: {e}")})),
        )
            .into_response(),
    }
}

// ------------------------------------------------------------ Static Assets

async fn handle_static(State(state): State<Arc<AppState>>, req: Request) -> Response {
    let path = req.uri().path().to_string();
    let query = req.uri().query().unwrap_or("");

    // Bootstrap session cookie on initial load: /?_ft=<token>
    if path == "/" {
        for (k, v) in url::form_urlencoded::parse(query.as_bytes()) {
            if k == "_ft" && v == state.auth_token {
                let mut resp = Redirect::temporary("/").into_response();
                let cookie_val = format!("{COOKIE_NAME}={}; Path=/; HttpOnly; SameSite=Strict", state.auth_token);
                if let Ok(hv) = HeaderValue::from_str(&cookie_val) {
                    resp.headers_mut().insert(header::SET_COOKIE, hv);
                }
                return resp;
            }
        }
    }

    if !is_authorized(&state, req.headers()) {
        return forbidden();
    }

    let rel = if path == "/" {
        "index.html"
    } else if path == "/setup" {
        "setup.html"
    } else if path == "/admin" {
        // Settings links to /admin, as on the server (which serves admin.html only there). The page
        // reads /api/admin/*, which the server still limits to admins.
        "admin.html"
    } else {
        path.trim_start_matches('/')
    };
    if rel.contains("..") || rel.starts_with('/') {
        return StatusCode::BAD_REQUEST.into_response();
    }
    let file_path: PathBuf = state.static_dir.join(rel);
    let Ok(canon_root) = std::fs::canonicalize(&state.static_dir) else {
        return (StatusCode::INTERNAL_SERVER_ERROR, "Static assets directory missing").into_response();
    };
    let Ok(canon_file) = std::fs::canonicalize(&file_path) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    if !canon_file.starts_with(&canon_root) || !canon_file.is_file() {
        return StatusCode::NOT_FOUND.into_response();
    }

    let Ok(mut bytes) = std::fs::read(&canon_file) else {
        return StatusCode::NOT_FOUND.into_response();
    };

    // Inject lightweight desktop stylesheet + client hook cleanly into index.html
    if rel == "index.html" {
        if let Ok(html) = String::from_utf8(bytes.clone()) {
            let injected = html.replace(
                "</body>",
                "<link rel=\"stylesheet\" href=\"/_desktop/desktop.css\">\n<script src=\"/_desktop/desktop.js\"></script>\n</body>",
            );
            bytes = injected.into_bytes();
        }
    }

    let mime = mime_guess::from_path(&canon_file)
        .first_or_octet_stream()
        .essence_str()
        .to_string();
    let mut resp = Response::new(Body::from(bytes));
    if let Ok(hv) = HeaderValue::from_str(&mime) {
        resp.headers_mut().insert(header::CONTENT_TYPE, hv);
    }
    resp.headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    resp.headers_mut()
        .insert(HeaderName::from_static("content-security-policy"), HeaderValue::from_static(CSP_HEADER));
    resp.headers_mut()
        .insert(HeaderName::from_static("x-content-type-options"), HeaderValue::from_static("nosniff"));
    resp
}

// ------------------------------------------------------------ /api/* Smart Proxy + Offline Mirror

fn is_sse_path(method: &Method, path: &str) -> bool {
    if *method != Method::GET {
        return false;
    }
    path == "/api/image/stream"
        || (path.starts_with("/api/jobs/") && path.ends_with("/events"))
        || (path.starts_with("/api/code/sessions/") && path.ends_with("/events"))
}

fn is_blob_path(method: &Method, path: &str) -> bool {
    if *method != Method::GET {
        return false;
    }
    path.starts_with("/api/files/")
        || path == "/api/img"
        || path.starts_with("/api/image/files/")
}

async fn handle_api(State(state): State<Arc<AppState>>, req: Request) -> Response {
    if !is_authorized(&state, req.headers()) {
        return forbidden();
    }

    let method = req.method().clone();
    let path = req.uri().path().to_string();
    let query_str = req.uri().query().map(str::to_string);
    let path_and_query = match &query_str {
        Some(q) if !q.is_empty() => format!("{path}?{q}"),
        _ => path.clone(),
    };
    let req_headers = req.headers().clone();

    let cfg = state.current_config();

    // SSE Streaming paths (live pass-through + passive write-through, or synthetic offline replay)
    if is_sse_path(&method, &path) {
        return handle_sse(state, &cfg, &path, &path_and_query, query_str.as_deref()).await;
    }

    // Read body (capped at 48 MiB matching server.py's MAX_BODY)
    let body_bytes = match axum::body::to_bytes(req.into_body(), 48 * 1024 * 1024).await {
        Ok(b) => b,
        Err(_) => return (StatusCode::PAYLOAD_TOO_LARGE, Json(json!({"error": "Body too large"}))).into_response(),
    };

    // Unconfigured server: serve straight from offline fallback
    if cfg.server_url.is_empty() {
        return offline_fallback(&state, &method, &path, &path_and_query, query_str.as_deref(), &body_bytes);
    }

    // Forward upstream
    let upstream_url = format!("{}{}", cfg.server_url.trim_end_matches('/'), path_and_query);
    let reqwest_method = match reqwest::Method::from_bytes(method.as_str().as_bytes()) {
        Ok(m) => m,
        Err(_) => return StatusCode::METHOD_NOT_ALLOWED.into_response(),
    };
    // Large transfers (blob downloads, uploads) have no total deadline: the 30 s client would cut
    // a slow 40 MB upload or download mid-body and report the whole app offline.
    let client = if is_blob_path(&method, &path) || body_bytes.len() > 1024 * 1024 || req_headers.contains_key("x-file-name") {
        &state.http_stream
    } else {
        &state.http
    };
    let mut builder = client
        .request(reqwest_method, &upstream_url)
        .header("Sec-Fetch-Site", "same-origin");
    if let Some(c) = cfg.cookie_header.as_deref().filter(|s| !s.is_empty()) {
        builder = builder.header("Cookie", c);
    }
    for hname in ["content-type", "x-file-name", "x-code-project", "accept"] {
        if let Some(v) = req_headers.get(hname) {
            if let Ok(s) = v.to_str() {
                builder = builder.header(hname, s);
            }
        }
    }
    if !body_bytes.is_empty() {
        builder = builder.body(body_bytes.clone());
    }

    match builder.send().await {
        Ok(resp) => {
            let status = resp.status();
            let resp_headers = resp.headers().clone();
            let ctype = resp_headers
                .get("content-type")
                .and_then(|v| v.to_str().ok())
                .unwrap_or("")
                .to_string();

            if is_auth_redirect_or_block(status, &ctype) {
                if let Ok(mut rt) = state.runtime.write() {
                    rt.connected = false;
                    rt.auth_required = true;
                    rt.last_error = Some("Session expired — sign in to reconnect.".into());
                }
                // Keep offline history usable even when CF Access expires!
                if method == Method::GET {
                    return offline_fallback(&state, &method, &path, &path_and_query, query_str.as_deref(), &body_bytes);
                }
                return (
                    StatusCode::UNAUTHORIZED,
                    Json(json!({"error": "Your session expired. Click Sign in in the top bar to reconnect."})),
                )
                    .into_response();
            }

            // Upstream reachable!
            let was_offline = !state.current_runtime().connected;
            if let Ok(mut rt) = state.runtime.write() {
                rt.connected = true;
                rt.auth_required = false;
                rt.last_error = None;
            }
            if was_offline {
                state.trigger_sync();
            }

            let resp_bytes = match resp.bytes().await {
                Ok(b) => b,
                // Never hand the page a truncated body as a 200.
                Err(e) => {
                    return (
                        StatusCode::BAD_GATEWAY,
                        Json(json!({"error": format!("The server's response was cut off: {e}")})),
                    )
                        .into_response();
                }
            };

            // Write-through into local SQLite / Blob mirror
            if status.is_success() {
                write_through(&state, &method, &path, &path_and_query, &ctype, &body_bytes, &resp_bytes);
            }

            let mut out = Response::builder()
                .status(StatusCode::from_u16(status.as_u16()).unwrap_or(StatusCode::OK));
            for (k, v) in resp_headers.iter() {
                let name = k.as_str().to_ascii_lowercase();
                if matches!(
                    name.as_str(),
                    "content-type"
                        | "cache-control"
                        | "content-disposition"
                        | "etag"
                        | "content-security-policy"
                        | "x-content-type-options"
                ) {
                    if let (Ok(hn), Ok(hv)) = (
                        HeaderName::from_bytes(name.as_bytes()),
                        HeaderValue::from_bytes(v.as_bytes()),
                    ) {
                        out = out.header(hn, hv);
                    }
                }
            }
            out.body(Body::from(resp_bytes))
                .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
        }
        Err(e) => {
            // A slow reply is not an offline server: only connection failures flip the app offline.
            if !e.is_connect() && (e.is_timeout() || e.is_body() || e.is_request()) {
                return (
                    StatusCode::GATEWAY_TIMEOUT,
                    Json(json!({"error": format!("The server did not finish in time: {e}")})),
                )
                    .into_response();
            }
            if let Ok(mut rt) = state.runtime.write() {
                rt.connected = false;
                rt.last_error = Some(e.to_string());
            }
            offline_fallback(&state, &method, &path, &path_and_query, query_str.as_deref(), &body_bytes)
        }
    }
}

fn write_through(
    state: &AppState,
    method: &Method,
    path: &str,
    path_and_query: &str,
    ctype: &str,
    req_body: &Bytes,
    resp_body: &Bytes,
) {
    let db = state.current_db();

    if is_blob_path(method, path) && !resp_body.is_empty() {
        let mime = ctype.split(';').next().unwrap_or("application/octet-stream").trim();
        let cache_key = if path == "/api/img" { path_and_query } else { path };
        db.put_blob(cache_key, mime, resp_body);
        return;
    }

    if *method == Method::GET {
        let Ok(val) = serde_json::from_slice::<Value>(resp_body) else {
            return;
        };
        if path == "/api/config" {
            db.set_kv("config", &val);
            if let Some(email) = val.get("user").and_then(Value::as_str) {
                let cur = state.current_config();
                if cur.account_email.as_deref() != Some(email) {
                    let _ = state.update_config(|c| c.account_email = Some(email.to_string()));
                }
            }
        } else if path == "/api/settings" {
            db.set_kv("settings", &val);
        } else if path == "/api/proposals" {
            db.set_kv("proposals", &val);
        } else if path == "/api/connectors" {
            db.set_kv("connectors", &val);
        } else if path == "/api/code/status" {
            db.set_kv("code_status", &val);
        } else if path == "/api/image/config" {
            db.set_kv("image_config", &val);
        } else if let Some(cid) = path.strip_prefix("/api/chats/") {
            if !cid.contains('/') && val.get("id").is_some() {
                let _ = db.upsert_chat(&val);
            }
        } else if path.starts_with("/api/profiles/") && path.ends_with("/memories") {
            let trimmed = path
                .trim_start_matches("/api/profiles/")
                .trim_end_matches("/memories");
            if !trimmed.is_empty() && !trimmed.contains('/') {
                db.set_memories(trimmed, &val);
            }
        } else if path == "/api/code/sessions" {
            if let Some(arr) = val.get("sessions").and_then(Value::as_array) {
                for s in arr {
                    db.upsert_code_session_meta(s);
                }
            }
        } else if path == "/api/image/gallery" {
            if let Some(arr) = val.get("items").and_then(Value::as_array) {
                db.upsert_gallery_items(arr);
            }
        } else if let Some(id) = path.strip_prefix("/api/image/gallery/") {
            if !id.contains('/') && val.get("id").is_some() {
                db.upsert_gallery_items(&[val]);
            }
        }
        return;
    }

    // Mutations while online: keep mirror immediately in sync
    if *method == Method::PUT {
        if let Some(cid) = path.strip_prefix("/api/chats/") {
            if let (Ok(req_v), Ok(resp_v)) = (
                serde_json::from_slice::<Value>(req_body),
                serde_json::from_slice::<Value>(resp_body),
            ) {
                if let Some(mut chat) = req_v.get("chat").cloned() {
                    if let (Some(obj), Some(rev)) = (chat.as_object_mut(), resp_v.get("rev").and_then(Value::as_i64)) {
                        obj.insert("id".into(), json!(cid));
                        obj.insert("rev".into(), json!(rev));
                        let _ = db.upsert_chat(&chat);
                    }
                }
            }
        } else if path == "/api/settings" {
            if let Ok(patch) = serde_json::from_slice::<Value>(req_body) {
                merge_settings_kv(&db, &patch);
            }
        }
    } else if *method == Method::POST {
        if path == "/api/jobs" {
            if let (Ok(req_v), Ok(resp_v)) = (
                serde_json::from_slice::<Value>(req_body),
                serde_json::from_slice::<Value>(resp_body),
            ) {
                if let Some(mut chat) = req_v.get("chat").cloned() {
                    if let (Some(obj), Some(rev)) = (chat.as_object_mut(), resp_v.get("rev").and_then(Value::as_i64)) {
                        obj.insert("rev".into(), json!(rev));
                        let _ = db.upsert_chat(&chat);
                    }
                }
            }
        }
    } else if *method == Method::DELETE {
        if path == "/api/chats" {
            db.delete_all_chats();
        } else if let Some(cid) = path.strip_prefix("/api/chats/") {
            if !cid.contains('/') {
                db.delete_chat(cid);
            }
        } else if let Some(sid) = path.strip_prefix("/api/code/sessions/") {
            if !sid.contains('/') {
                db.delete_code_session(sid);
            }
        } else if let Some(id) = path.strip_prefix("/api/image/gallery/") {
            if !id.contains('/') {
                db.delete_gallery_item(id);
            }
        }
    }
}

fn merge_settings_kv(db: &crate::db::MirrorDb, patch: &Value) {
    let mut cur = db.get_kv("settings").unwrap_or_else(|| json!({}));
    if let (Some(base), Some(over)) = (cur.as_object_mut(), patch.as_object()) {
        for (k, v) in over {
            base.insert(k.clone(), v.clone());
        }
    }
    db.set_kv("settings", &cur);
}

// ------------------------------------------------------------ SSE Streaming & Offline Code Replay

async fn handle_sse(
    state: Arc<AppState>,
    cfg: &DesktopConfig,
    path: &str,
    path_and_query: &str,
    _query: Option<&str>,
) -> Response {
    let code_sid = path
        .strip_prefix("/api/code/sessions/")
        .and_then(|rest| rest.strip_suffix("/events"))
        .map(str::to_string);
    let is_job_stream = path.starts_with("/api/jobs/") && path.ends_with("/events");

    if !cfg.server_url.is_empty() {
        let upstream_url = format!("{}{}", cfg.server_url.trim_end_matches('/'), path_and_query);
        let mut req = state.http_stream.get(&upstream_url).header("Accept", "text/event-stream");
        if let Some(c) = cfg.cookie_header.as_deref().filter(|s| !s.is_empty()) {
            req = req.header("Cookie", c);
        }
        if let Ok(resp) = req.send().await {
            let status = resp.status();
            let ctype = resp
                .headers()
                .get("content-type")
                .and_then(|v| v.to_str().ok())
                .unwrap_or("")
                .to_string();
            if is_job_stream && !(status.is_success() && ctype.contains("text/event-stream")) {
                // Upstream answered with something other than a stream. Report it honestly so the
                // page can show "signed out" or "reply lost" instead of retrying forever; only a
                // connect error or a 5xx falls through to the offline reply below.
                if is_auth_redirect_or_block(status, &ctype) {
                    if let Ok(mut rt) = state.runtime.write() {
                        rt.connected = false;
                        rt.auth_required = true;
                        rt.last_error = Some("Session expired — sign in to reconnect.".into());
                    }
                    return (
                        StatusCode::UNAUTHORIZED,
                        Json(json!({"error": "Your session expired. Click Sign in in the top bar to reconnect."})),
                    )
                        .into_response();
                }
                if status.is_client_error() {
                    let code = StatusCode::from_u16(status.as_u16()).unwrap_or(StatusCode::NOT_FOUND);
                    return (code, Json(json!({"error": "The server has no stream for this reply."}))).into_response();
                }
            }
            if status.is_success() && ctype.contains("text/event-stream") {
                let st_clone = state.clone();
                let mut byte_stream = resp.bytes_stream();
                let body_stream = async_stream::stream! {
                    let mut line_buf = String::new();
                    let mut cur_event = String::new();
                    let mut last_state_val: Option<Value> = None;
                    let mut pending_frames: Vec<Value> = Vec::new();
                    let mut pending_reset = false;

                    while let Some(chunk_res) = byte_stream.next().await {
                        match chunk_res {
                            Ok(chunk) => {
                                // Passively mirror Code frames and detect job completion
                                if code_sid.is_some() || is_job_stream {
                                    if let Ok(text) = std::str::from_utf8(&chunk) {
                                        line_buf.push_str(text);
                                        while let Some(pos) = line_buf.find('\n') {
                                            let line = line_buf[..pos].trim_end_matches('\r').to_string();
                                            line_buf.drain(..=pos);
                                            if line.is_empty() {
                                                cur_event.clear();
                                            } else if let Some(ev) = line.strip_prefix("event:") {
                                                cur_event = ev.trim().to_string();
                                            } else if let Some(data) = line.strip_prefix("data:") {
                                                let payload = data.trim();
                                                if let Ok(v) = serde_json::from_str::<Value>(payload) {
                                                    if code_sid.is_some() {
                                                        if cur_event == "state" {
                                                            pending_reset = v.get("reset").and_then(Value::as_bool).unwrap_or(false);
                                                            last_state_val = Some(v);
                                                        } else {
                                                            pending_frames.push(v);
                                                        }
                                                    } else if is_job_stream && v.get("done").and_then(Value::as_bool) == Some(true) {
                                                        st_clone.trigger_sync();
                                                    }
                                                }
                                            }
                                        }
                                        if let Some(ref sid) = code_sid {
                                            if !pending_frames.is_empty() || pending_reset {
                                                let state_obj = last_state_val
                                                    .clone()
                                                    .unwrap_or_else(|| json!({"id": sid}));
                                                let frames = std::mem::take(&mut pending_frames);
                                                let reset = std::mem::take(&mut pending_reset);
                                                let _ = st_clone.current_db().save_code_history(sid, &state_obj, &frames, reset);
                                            }
                                        }
                                    }
                                }
                                yield Ok::<Bytes, std::io::Error>(chunk);
                            }
                            Err(_) => break,
                        }
                    }
                };
                return Response::builder()
                    .status(StatusCode::OK)
                    .header(header::CONTENT_TYPE, "text/event-stream")
                    .header(header::CACHE_CONTROL, "no-cache, no-transform")
                    .body(Body::from_stream(body_stream))
                    .unwrap();
            }
        }
    }

    // Offline SSE replay for Code sessions!
    if let Some(sid) = code_sid {
        let db = state.current_db();
        if let Some((mut replay_state, frames)) = db.get_code_replay(&sid) {
            if let Some(obj) = replay_state.as_object_mut() {
                obj.insert("reset".into(), Value::Bool(true));
            }
            let stream = async_stream::stream! {
                yield Ok::<Bytes, std::io::Error>(Bytes::from_static(b": offline-replay\n\n"));
                let state_line = format!("event: state\ndata: {}\n\n", serde_json::to_string(&replay_state).unwrap_or_else(|_| "{}".into()));
                yield Ok::<Bytes, std::io::Error>(Bytes::from(state_line));
                for f in frames {
                    let id_part = f.get("n").and_then(Value::as_i64).map(|n| format!("id: {n}\n")).unwrap_or_default();
                    let line = format!("{id_part}data: {}\n\n", serde_json::to_string(&f).unwrap_or_else(|_| "{}".into()));
                    yield Ok::<Bytes, std::io::Error>(Bytes::from(line));
                }
                let note = json!({"type": "notice", "text": "Offline snapshot — reconnect to continue this session."});
                yield Ok::<Bytes, std::io::Error>(Bytes::from(format!("data: {}\n\n", note)));
                // Hold stream open with gentle keepalives so code.js stays cleanly rendered
                loop {
                    tokio::time::sleep(Duration::from_secs(20)).await;
                    yield Ok::<Bytes, std::io::Error>(Bytes::from_static(b": offline-ping\n\n"));
                }
            };
            return Response::builder()
                .status(StatusCode::OK)
                .header(header::CONTENT_TYPE, "text/event-stream")
                .header(header::CACHE_CONTROL, "no-cache, no-transform")
                .body(Body::from_stream(stream))
                .unwrap();
        }
        return (
            StatusCode::NOT_FOUND,
            Json(json!({"error": "This Code session hasn't been synced for offline viewing yet."})),
        )
            .into_response();
    }

    // Quiet offline stream for /api/image/stream
    if path == "/api/image/stream" {
        let stream = async_stream::stream! {
            yield Ok::<Bytes, std::io::Error>(Bytes::from_static(b": offline\n\n"));
            loop {
                tokio::time::sleep(Duration::from_secs(25)).await;
                yield Ok::<Bytes, std::io::Error>(Bytes::from_static(b": offline-ping\n\n"));
            }
        };
        return Response::builder()
            .status(StatusCode::OK)
            .header(header::CONTENT_TYPE, "text/event-stream")
            .header(header::CACHE_CONTROL, "no-cache")
            .body(Body::from_stream(stream))
            .unwrap();
    }

    (
        StatusCode::SERVICE_UNAVAILABLE,
        Json(json!({"error": "Offline — reconnect to stream live replies."})),
    )
        .into_response()
}

// ------------------------------------------------------------ Offline Fallback Router

fn parse_query_map(q: Option<&str>) -> HashMap<String, String> {
    let mut map = HashMap::new();
    if let Some(raw) = q {
        for (k, v) in url::form_urlencoded::parse(raw.as_bytes()) {
            map.insert(k.into_owned(), v.into_owned());
        }
    }
    map
}

fn offline_fallback(
    state: &AppState,
    method: &Method,
    path: &str,
    path_and_query: &str,
    query: Option<&str>,
    body_bytes: &Bytes,
) -> Response {
    let db = state.current_db();
    let rt = state.current_runtime();
    let qmap = parse_query_map(query);

    if *method == Method::GET {
        if path == "/api/config" {
            let mut cfg = db.get_kv("config").unwrap_or_else(|| {
                json!({
                    "online": false,
                    "model_name": rt.model_name.clone().unwrap_or_else(|| "Shiel".into()),
                    "user": state.current_config().account_email.unwrap_or_else(|| "local".into()),
                    "code": db.get_kv("code_status").is_some(),
                    "image": db.get_kv("image_config").is_some(),
                })
            });
            if let Some(obj) = cfg.as_object_mut() {
                obj.insert("online".into(), Value::Bool(false));
                obj.insert("desktop_offline".into(), Value::Bool(true));
                obj.insert("desktop_auth_required".into(), Value::Bool(rt.auth_required));
                if db.get_kv("code_status").is_some() || !db.list_code_sessions(None).is_empty() {
                    obj.insert("code".into(), Value::Bool(true));
                }
            }
            return Json(cfg).into_response();
        }
        if path == "/api/settings" {
            return Json(db.get_kv("settings").unwrap_or_else(|| json!({}))).into_response();
        }
        if path == "/api/proposals" {
            return Json(db.get_kv("proposals").unwrap_or_else(|| json!({"proposals": [], "counts": {}, "total": 0})))
                .into_response();
        }
        if path == "/api/connectors" {
            return Json(db.get_kv("connectors").unwrap_or_else(|| json!({"servers": [], "skills": [], "plugins": []})))
                .into_response();
        }
        if path == "/api/chats" {
            return Json(json!({ "chats": db.list_chats() })).into_response();
        }
        if let Some(cid) = path.strip_prefix("/api/chats/") {
            if !cid.contains('/') {
                return match db.get_chat(cid) {
                    Some(doc) => Json(doc).into_response(),
                    None => (
                        StatusCode::NOT_FOUND,
                        Json(json!({"error": "This chat isn't cached offline yet."})),
                    )
                        .into_response(),
                };
            }
        }
        if path.starts_with("/api/profiles/") && path.ends_with("/memories") {
            let pid = path
                .trim_start_matches("/api/profiles/")
                .trim_end_matches("/memories");
            return Json(db.get_memories(pid).unwrap_or_else(|| json!({"memories": []}))).into_response();
        }
        if path == "/api/code/status" {
            let mut st = db.get_kv("code_status").unwrap_or_else(|| {
                json!({
                    "up": false,
                    "projects": [],
                    "agents": [],
                })
            });
            if let Some(obj) = st.as_object_mut() {
                obj.insert("up".into(), Value::Bool(false));
                obj.insert("offline".into(), Value::Bool(true));
            }
            return Json(st).into_response();
        }
        if path == "/api/code/sessions" {
            let proj = qmap.get("project").map(String::as_str);
            return Json(json!({ "sessions": db.list_code_sessions(proj) })).into_response();
        }
        if path == "/api/image/config" {
            let mut st = db.get_kv("image_config").unwrap_or_else(|| json!({"online": false, "models": []}));
            if let Some(obj) = st.as_object_mut() {
                obj.insert("online".into(), Value::Bool(false));
            }
            return Json(st).into_response();
        }
        if path == "/api/image/gallery" {
            let before = qmap.get("before").map(String::as_str);
            let limit = qmap
                .get("limit")
                .and_then(|s| s.parse::<usize>().ok())
                .unwrap_or(60);
            return Json(db.list_gallery(before, limit)).into_response();
        }
        if let Some(id) = path.strip_prefix("/api/image/gallery/") {
            if !id.contains('/') {
                return match db.get_gallery_item(id) {
                    Some(it) => Json(it).into_response(),
                    None => (StatusCode::NOT_FOUND, Json(json!({"error": "Image not cached offline."}))).into_response(),
                };
            }
        }
        if is_blob_path(method, path) {
            let cache_key = if path == "/api/img" { path_and_query } else { path };
            if let Some((mime, bytes)) = db.get_blob(cache_key) {
                return Response::builder()
                    .status(StatusCode::OK)
                    .header(header::CONTENT_TYPE, mime)
                    .header(header::CACHE_CONTROL, "private, max-age=3600")
                    .header("x-content-type-options", "nosniff")
                    .header("content-security-policy", OFFLINE_BLOB_CSP)
                    .body(Body::from(bytes))
                    .unwrap();
            }
            return (StatusCode::NOT_FOUND, "Not cached offline").into_response();
        }
        if path == "/api/activity" {
            return Json(json!({"v": 0, "items": []})).into_response();
        }
    }

    // Offline optimistic mutations for organizing history + display settings
    if *method == Method::PUT {
        if let Some(cid) = path.strip_prefix("/api/chats/") {
            if let Ok(req_v) = serde_json::from_slice::<Value>(body_bytes) {
                if let Some(mut chat) = req_v.get("chat").cloned() {
                    let next_rev = req_v.get("rev").and_then(Value::as_i64).unwrap_or(0) + 1;
                    if let Some(obj) = chat.as_object_mut() {
                        obj.insert("id".into(), json!(cid));
                        obj.insert("rev".into(), json!(next_rev));
                    }
                    let _ = db.upsert_chat(&chat);
                    if let Ok(raw) = std::str::from_utf8(body_bytes) {
                        db.enqueue_outbox("PUT", path, Some(raw));
                    }
                    return Json(json!({"rev": next_rev, "queued": true})).into_response();
                }
            }
        } else if path == "/api/settings" {
            if let Ok(patch) = serde_json::from_slice::<Value>(body_bytes) {
                merge_settings_kv(&db, &patch);
                if let Ok(raw) = std::str::from_utf8(body_bytes) {
                    db.enqueue_outbox("PUT", path, Some(raw));
                }
                return Json(json!({"ok": true, "queued": true})).into_response();
            }
        }
    }

    if *method == Method::DELETE {
        if let Some(cid) = path.strip_prefix("/api/chats/") {
            if !cid.contains('/') {
                db.delete_chat(cid);
                db.enqueue_outbox("DELETE", path, None);
                return Json(json!({"ok": true, "queued": true})).into_response();
            }
        }
    }

    if path == "/api/presence" || path == "/api/activity/seen" {
        return Json(json!({"ok": true})).into_response();
    }

    (
        StatusCode::SERVICE_UNAVAILABLE,
        Json(json!({
            "error": "You're offline. Your chat and work history is available to browse and search; reconnect to run live prompts."
        })),
    )
        .into_response()
}

#[cfg(test)]
mod tests {
    use super::*;
    use http_body_util::BodyExt;
    use tempfile::tempdir;
    use tower::ServiceExt;

    #[tokio::test]
    async fn offline_switch_to_new_server_drops_old_session_cookie() {
        let data = tempdir().unwrap();
        let assets = tempdir().unwrap();
        let state = AppState::new(data.path().into(), assets.path().into()).unwrap();
        state.update_config(|c| {
            c.server_url = "http://127.0.0.1:9".into();
            c.cookie_header = Some("session=x".into());
            c.account_email = Some("a@b".into());
        }).unwrap();
        let cookie = format!("{COOKIE_NAME}={}", state.auth_token);
        let app = build_router(state.clone());
        let connect = |url: &str| Request::builder().method("POST").uri("/_desktop/connect")
            .header(header::COOKIE, &cookie).header(header::CONTENT_TYPE, "application/json")
            .body(Body::from(json!({"server_url": url}).to_string())).unwrap();
        // Same URL, unreachable: the cookie survives a temporary outage.
        let _ = app.clone().oneshot(connect("http://127.0.0.1:9")).await.unwrap();
        assert_eq!(state.current_config().cookie_header.as_deref(), Some("session=x"));
        // Different URL, unreachable: the old server's credentials are dropped.
        let _ = app.oneshot(connect("http://127.0.0.1:19")).await.unwrap();
        let cfg = state.current_config();
        assert!(cfg.cookie_header.is_none() && cfg.account_email.is_none());
    }

    #[tokio::test]
    async fn local_code_never_falls_back_and_rejects_cross_origin() {
        let data = tempdir().unwrap();
        let assets = tempdir().unwrap();
        let state = AppState::new(data.path().into(), assets.path().into()).unwrap();
        state.update_config(|c| { c.server_url = "http://127.0.0.1:9".into(); c.account_email = Some("local".into()); }).unwrap();
        let cookie = format!("{COOKIE_NAME}={}", state.auth_token);
        let app = build_router(state);
        let req = Request::builder().uri("/_desktop/local-code/status").header(header::COOKIE, &cookie).body(Body::empty()).unwrap();
        assert_eq!(app.clone().oneshot(req).await.unwrap().status(), StatusCode::SERVICE_UNAVAILABLE);
        let req = Request::builder().uri("/_desktop/local-code/status").header(header::COOKIE, &cookie)
            .header(header::HOST, "127.0.0.1:18490").header(header::ORIGIN, "https://example.com")
            .body(Body::empty()).unwrap();
        assert_eq!(app.oneshot(req).await.unwrap().status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn gateway_enforces_token_and_serves_offline_history() {
        let data = tempdir().unwrap();
        let static_dir = tempdir().unwrap();
        std::fs::write(static_dir.path().join("index.html"), "<html><body>hi</body></html>").unwrap();

        let state = AppState::new(data.path().to_path_buf(), static_dir.path().to_path_buf()).unwrap();
        let db = state.current_db();
        db.upsert_chat(&json!({
            "id": "chat_offline1",
            "title": "Flight Notes",
            "profile": "normal",
            "created": 1700000000000.0,
            "updated": 1700000001000.0,
            "rev": 2,
            "messages": [{"id": "u1", "role": "user", "text": "Offline airplane memo"}]
        }))
        .unwrap();

        let app = build_router(state.clone());

        // 1. Rejects requests without desktop cookie
        let res = app
            .clone()
            .oneshot(Request::builder().uri("/api/chats").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::FORBIDDEN);

        // 2. Serves index.html with injected desktop scripts when cookie matches
        let cookie = format!("{COOKIE_NAME}={}", state.auth_token);
        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        let html = String::from_utf8(res.into_body().collect().await.unwrap().to_bytes().to_vec()).unwrap();
        assert!(html.contains("/_desktop/desktop.js"));

        // 3. Serves offline chats and search from SQLite mirror
        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/chats")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        let body: Value =
            serde_json::from_slice(&res.into_body().collect().await.unwrap().to_bytes()).unwrap();
        assert_eq!(body["chats"].as_array().unwrap().len(), 1);
        assert_eq!(body["chats"][0]["title"], "Flight Notes");

        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/_desktop/search?q=airplane")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        let sbody: Value =
            serde_json::from_slice(&res.into_body().collect().await.unwrap().to_bytes()).unwrap();
        assert_eq!(sbody["hits"][0]["id"], "chat_offline1");
    }

    #[tokio::test]
    async fn end_to_end_sync_then_full_offline_replay_and_outbox() {
        use axum::routing::get as ax_get;

        // Spin up a mock upstream Shiel server
        let upstream_router = Router::new()
            .route(
                "/api/config",
                ax_get(|| async {
                    Json(json!({"online": true, "user": "alice@example.com", "model_name": "Qwen4 35B", "code": true}))
                }),
            )
            .route(
                "/api/settings",
                ax_get(|| async { Json(json!({"profiles": [{"id": "normal", "name": "Normal"}]})) }),
            )
            .route(
                "/api/profiles/normal/memories",
                ax_get(|| async { Json(json!({"memories": [{"id": 1, "text": "Prefers Rust"}]})) }),
            )
            .route(
                "/api/chats",
                ax_get(|| async {
                    Json(json!({"chats": [{"id": "c_sync1", "title": "Rust Tauri Plan", "updated": 1700000100000.0, "rev": 2}]}))
                }),
            )
            .route(
                "/api/chats/c_sync1",
                ax_get(|| async {
                    Json(json!({
                        "id": "c_sync1",
                        "title": "Rust Tauri Plan",
                        "profile": "normal",
                        "created": 1700000000000.0,
                        "updated": 1700000100000.0,
                        "pinned": false,
                        "rev": 2,
                        "messages": [
                            {"id": "m1", "role": "user", "text": "Inspect attached diagram", "files": [{"id": "file_img1", "name": "arch.png"}]},
                            {"id": "m2", "role": "assistant", "content": "Looks clean and lightweight."}
                        ]
                    }))
                }),
            )
            .route(
                "/api/files/file_img1",
                ax_get(|| async { ([(header::CONTENT_TYPE, "image/png")], Bytes::from_static(b"\x89PNGmock")) }),
            )
            .route(
                "/api/code/status",
                ax_get(|| async { Json(json!({"up": true, "projects": [{"path": "/repo/shiel"}], "agents": [{"id": "qwen"}]})) }),
            )
            .route(
                "/api/code/sessions",
                ax_get(|| async {
                    Json(json!({"sessions": [{"id": "sess_work1", "project": "/repo/shiel", "agent": "qwen", "title": "Add gateway", "updatedAt": "2026-12-06T14:00:00Z"}]}))
                }),
            )
            .route(
                "/api/code/sessions/sess_work1/history",
                ax_get(|| async {
                    Json(json!({
                        "state": {"id": "sess_work1", "epoch": "ep9", "project": "/repo/shiel", "alive": false, "busy": false},
                        "frames": [
                            {"n": 1, "type": "user_chunk", "text": "Build offline mirror"},
                            {"n": 2, "type": "tool", "id": "t1", "command": "cargo check", "path": "src/gateway.rs"},
                            {"n": 3, "type": "message_chunk", "text": "Offline mirror ready."}
                        ],
                        "reset": true
                    }))
                }),
            );

        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let up_port = listener.local_addr().unwrap().port();
        let up_task = tokio::spawn(async move {
            let _ = axum::serve(listener, upstream_router).await;
        });

        let data = tempdir().unwrap();
        let static_dir = tempdir().unwrap();
        std::fs::write(static_dir.path().join("index.html"), "<html><body></body></html>").unwrap();

        let state = AppState::new(data.path().to_path_buf(), static_dir.path().to_path_buf()).unwrap();
        state
            .update_config(|c| c.server_url = format!("http://127.0.0.1:{up_port}"))
            .unwrap();

        // Run background sync against mock server
        sync::sync_once(state.clone()).await;

        // Shut down upstream server to simulate going completely offline
        up_task.abort();
        tokio::time::sleep(Duration::from_millis(20)).await;

        let app = build_router(state.clone());
        let cookie = format!("{COOKIE_NAME}={}", state.auth_token);

        // Offline: attachment blob is served from local cache
        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/files/file_img1")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        assert_eq!(
            res.into_body().collect().await.unwrap().to_bytes(),
            Bytes::from_static(b"\x89PNGmock")
        );

        // Offline: Code sessions list + synthetic SSE replay work
        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/code/sessions?project=all")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        let sess_val: Value =
            serde_json::from_slice(&res.into_body().collect().await.unwrap().to_bytes()).unwrap();
        assert_eq!(sess_val["sessions"][0]["id"], "sess_work1");

        // Offline: unified search finds both chat content and Code tool command
        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/_desktop/search?q=cargo")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let hits: Value =
            serde_json::from_slice(&res.into_body().collect().await.unwrap().to_bytes()).unwrap();
        assert_eq!(hits["hits"][0]["kind"], "code");
        assert_eq!(hits["hits"][0]["id"], "sess_work1");

        // Offline: rename chat optimistically queues into outbox
        let put_body = json!({
            "chat": {"id": "c_sync1", "title": "Renamed Offline", "profile": "normal", "created": 1700000000000.0, "updated": 1700000200000.0, "pinned": true, "messages": []},
            "rev": 2
        });
        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::PUT)
                    .uri("/api/chats/c_sync1")
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(put_body.to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        assert_eq!(state.current_db().stats().outbox_count, 1);
        assert_eq!(state.current_db().get_chat("c_sync1").unwrap()["title"], "Renamed Offline");
    }

    #[tokio::test]
    async fn setup_routes_serve_wizard_and_complete_connects_local_server() {
        use axum::routing::get as ax_get;

        let mock_shiel = Router::new().route(
            "/api/config",
            ax_get(|| async {
                Json(json!({"online": true, "user": "local", "model_name": "Qwen4 35B"}))
            }),
        );
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let shiel_port = listener.local_addr().unwrap().port();
        let shiel_task = tokio::spawn(async move {
            let _ = axum::serve(listener, mock_shiel).await;
        });

        let data = tempdir().unwrap();
        let static_dir = tempdir().unwrap();
        std::fs::write(static_dir.path().join("setup.html"), "<html><body>Shiel Setup</body></html>").unwrap();
        std::fs::write(static_dir.path().join("admin.html"), "<html><body>Shiel Admin</body></html>").unwrap();

        let state = AppState::new(data.path().to_path_buf(), static_dir.path().to_path_buf()).unwrap();
        let app = build_router(state.clone());
        let cookie = format!("{COOKIE_NAME}={}", state.auth_token);

        // /setup serves setup.html behind desktop auth cookie
        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/setup?embedded=1")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        let html = String::from_utf8(res.into_body().collect().await.unwrap().to_bytes().to_vec()).unwrap();
        assert!(html.contains("Shiel Setup"));

        // /admin serves admin.html (Settings links there)
        let res = app
            .clone()
            .oneshot(Request::builder().uri("/admin").header(header::COOKIE, &cookie).body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        let html = String::from_utf8(res.into_body().collect().await.unwrap().to_bytes().to_vec()).unwrap();
        assert!(html.contains("Shiel Admin"));

        // /_desktop/setup/status reports idle before launch
        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/_desktop/setup/status")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        let st: Value = serde_json::from_slice(&res.into_body().collect().await.unwrap().to_bytes()).unwrap();
        assert_eq!(st["phase"], "idle");
        assert_eq!(st["ready"], false);

        // /_desktop/setup/stream requires desktop auth ...
        let res = app
            .clone()
            .oneshot(Request::builder().uri("/_desktop/setup/stream").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::FORBIDDEN);
        // ... and pushes the current snapshot immediately as an SSE event
        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/_desktop/setup/stream")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        assert_eq!(res.headers()[header::CONTENT_TYPE], "text/event-stream");
        let mut body = res.into_body();
        let frame = tokio::time::timeout(Duration::from_secs(5), body.frame())
            .await
            .expect("first SSE frame")
            .unwrap()
            .unwrap();
        let text = String::from_utf8(frame.into_data().unwrap().to_vec()).unwrap();
        assert!(text.starts_with("data: "), "{text}");
        let ev: Value = serde_json::from_str(text.trim_start_matches("data: ").trim()).unwrap();
        assert_eq!(ev["phase"], "idle");
        assert_eq!(ev["runtime"], "unknown");
        drop(body);

        // /_desktop/setup/complete saves server_url and marks desktop connected
        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/_desktop/setup/complete")
                    .header(header::COOKIE, &cookie)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(json!({"server_url": format!("http://127.0.0.1:{shiel_port}")}).to_string()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        let done: Value = serde_json::from_slice(&res.into_body().collect().await.unwrap().to_bytes()).unwrap();
        assert_eq!(done["ok"], true);
        assert_eq!(done["connected"], true);
        assert_eq!(state.current_config().server_url, format!("http://127.0.0.1:{shiel_port}"));

        shiel_task.abort();
    }

    #[tokio::test]
    async fn desktop_assets_and_csp_enable_tauri_drag_region() {
        let data = tempdir().unwrap();
        let static_dir = tempdir().unwrap();
        std::fs::write(static_dir.path().join("index.html"), "<html><body></body></html>").unwrap();

        let state = AppState::new(data.path().to_path_buf(), static_dir.path().to_path_buf()).unwrap();
        let app = build_router(state.clone());
        let cookie = format!("{COOKIE_NAME}={}", state.auth_token);

        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        let csp = res.headers()["content-security-policy"].to_str().unwrap();
        assert!(csp.contains("connect-src 'self' ipc: http://ipc.localhost https://ipc.localhost"), "{csp}");

        let res = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/_desktop/desktop.js")
                    .header(header::COOKIE, &cookie)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        let js = String::from_utf8(res.into_body().collect().await.unwrap().to_bytes().to_vec()).unwrap();
        assert!(js.contains("data-tauri-drag-region"));
    }

    async fn mock_upstream(status_line: &'static str) -> String {
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = l.local_addr().unwrap();
        tokio::spawn(async move {
            loop {
                let Ok((mut s, _)) = l.accept().await else { return };
                tokio::spawn(async move {
                    use tokio::io::{AsyncReadExt, AsyncWriteExt};
                    let mut buf = [0u8; 2048];
                    let _ = s.read(&mut buf).await;
                    let body = "{}";
                    let r = format!("HTTP/1.1 {status_line}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
                    let _ = s.write_all(r.as_bytes()).await;
                });
            }
        });
        format!("http://{addr}")
    }

    #[tokio::test]
    async fn job_stream_reports_upstream_404_and_401_not_offline() {
        for (line, want, auth) in [("404 Not Found", StatusCode::NOT_FOUND, false), ("401 Unauthorized", StatusCode::UNAUTHORIZED, true)] {
            let url = mock_upstream(line).await;
            let data = tempdir().unwrap();
            let assets = tempdir().unwrap();
            let state = AppState::new(data.path().into(), assets.path().into()).unwrap();
            state.update_config(|c| { c.server_url = url.clone(); }).unwrap();
            let cookie = format!("{COOKIE_NAME}={}", state.auth_token);
            let app = build_router(state.clone());
            let req = Request::builder().uri("/api/jobs/abc/events").header(header::COOKIE, &cookie).body(Body::empty()).unwrap();
            let res = app.oneshot(req).await.unwrap();
            assert_eq!(res.status(), want);
            assert_eq!(state.current_runtime().auth_required, auth);
        }
    }
}
