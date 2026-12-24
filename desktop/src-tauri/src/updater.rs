//! In-app updates with a recorded rollback path.
//!
//! # Flow
//!
//! 1. 30 s after launch, then every 24 h, [`start`] asks the signed update manifest (the
//!    `plugins.updater.endpoints` in `tauri.conf.json`, a `latest.json` on the GitHub release)
//!    whether a newer version exists. Nothing is ever installed without the person clicking
//!    "Update and restart". `desktop.json` -> `auto_check_updates` (default true) turns the
//!    background checks off; the manual check route still works.
//! 2. The page (`ui/updater.js`) talks to this module over the loopback gateway, like the rest of
//!    the desktop UI: `routes()` below, all behind the gateway's auth cookie and an
//!    `x-shiel-update: 1` header on POST. The plugin's own IPC commands are NOT granted to any
//!    window (no `updater:*` permission in `capabilities/`), so nothing but these routes can
//!    trigger a download.
//! 3. The plugin downloads the installer, verifies its minisign signature against
//!    `plugins.updater.pubkey` and installs it; we then restart.
//!
//! # Disabled states (silent, never a crash)
//!
//! The updater is off when the public key is still the build placeholder
//! ([`PUBKEY_PLACEHOLDER`]; local builds and `tauri dev`), and on Linux when the app is not an
//! AppImage (a `.deb` is owned by the package manager). The UI then shows nothing.
//!
//! # Privacy
//!
//! The update request is a plain GET of the manifest. It carries no install ID and no extra query
//! fields or headers. Founder decision 4 (an anonymous active-install count) is open; the only
//! place to add anything is the marked hook in [`UpdaterService::check`].
//!
//! # Rollback and its limits
//!
//! The plugin cannot downgrade, so rollback is "record, detect, point at the old installer":
//!
//! * Before installing we write `update-state.json` in the app data folder with
//!   `{previous_version, new_version, installed_at, phase: "pending"}` (see [`InstallRecord`]).
//! * First start on `new_version`: `pending` -> `pending_confirm`, start counter 1
//!   ([`on_startup`]). 20 s after launch with the main window alive, [`confirm`] moves it to `ok`.
//! * A start that finds `pending_confirm` again (the previous start never got to confirm: a crash
//!   loop, or the person quit within 20 s twice) bumps the counter. At [`CRASH_STARTS`] (2) the
//!   page shows "Shiel didn't start cleanly after the update" with "Download version X" (opens
//!   that release page in the browser), "Skip this version" and "Dismiss".
//! * "Skip this version" stores the version in `skipped_version`; checks no longer offer it.
//!
//! Limits, per OS:
//!
//! * No automatic downgrade anywhere: the person installs the older release themselves.
//! * If the new version crashes before the gateway serves the page, the notice cannot render
//!   either (it lives in the page). The state file still records it, and the old release page
//!   stays the manual path. A hard crash at launch is the case this does NOT cover.
//! * macOS: the old `.dmg` is dragged over `/Applications/Shiel.app`. Windows: the old
//!   `-setup.exe` runs over the new install. Linux: only AppImage builds auto-update; reinstalling
//!   a `.deb` is the person's package manager's job.
//! * The state file is app-local, not signed; it is a convenience, not a security boundary (the
//!   security boundary is the manifest signature).

use crate::{gateway::is_authorized, state::AppState};
use axum::{
    extract::State,
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    path::{Path, PathBuf},
    sync::{Arc, Mutex, OnceLock},
    time::Duration,
};
use tauri::AppHandle;
use tauri_plugin_updater::UpdaterExt;

/// The value `tauri.conf.json` ships for `plugins.updater.pubkey`. CI replaces it from a secret;
/// while it is still here the updater stays off.
pub const PUBKEY_PLACEHOLDER: &str = "REPLACED_AT_BUILD_TIME";
/// Where "Download version X" points; the tag is `v<version>`.
pub const RELEASES_URL: &str = "https://github.com/shiel-app/shiel-app/releases/tag/";
/// Consecutive starts on a new version without reaching [`confirm`] before the page offers the old one.
pub const CRASH_STARTS: u32 = 2;
const FIRST_CHECK_DELAY: Duration = Duration::from_secs(30);
const CHECK_EVERY: Duration = Duration::from_secs(24 * 60 * 60);
const CONFIRM_AFTER: Duration = Duration::from_secs(20);
const STATE_FILE: &str = "update-state.json";

// ------------------------------------------------------------ pure state machine

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Phase {
    /// Written just before the installer runs.
    Pending,
    /// The new version has started at least once but has not proven itself yet.
    PendingConfirm,
    /// The new version ran for [`CONFIRM_AFTER`] with its window up.
    Ok,
    /// The person dismissed the rollback notice.
    Dismissed,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct InstallRecord {
    pub previous_version: String,
    pub new_version: String,
    pub installed_at: String,
    #[serde(rename = "state")]
    pub phase: Phase,
    /// Starts on `new_version` that did not reach `ok`.
    #[serde(default)]
    pub unconfirmed_starts: u32,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct StateFile {
    #[serde(default)]
    pub install: Option<InstallRecord>,
    /// A version the person chose not to be offered.
    #[serde(default)]
    pub skipped_version: Option<String>,
}

/// Version strings go into a URL and the state file: allow only what a release tag can contain.
pub fn valid_version(v: &str) -> bool {
    !v.is_empty()
        && v.len() <= 64
        && v.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '+'))
}

pub fn release_url(version: &str) -> Option<String> {
    valid_version(version).then(|| format!("{RELEASES_URL}v{}", version.trim_start_matches('v')))
}

/// Recorded just before the installer runs.
pub fn begin_install(mut file: StateFile, previous: &str, new: &str, now: &str) -> StateFile {
    file.install = Some(InstallRecord {
        previous_version: previous.to_string(),
        new_version: new.to_string(),
        installed_at: now.to_string(),
        phase: Phase::Pending,
        unconfirmed_starts: 0,
    });
    file
}

/// What the page should say about the last update, decided at launch.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Startup {
    Nothing,
    /// The new version has not confirmed itself in [`CRASH_STARTS`] starts.
    Rollback { previous_version: String, new_version: String },
}

/// Applied once per launch with the version that is running now.
pub fn on_startup(mut file: StateFile, running: &str) -> (StateFile, Startup) {
    let Some(mut rec) = file.install.take() else {
        return (file, Startup::Nothing);
    };
    match rec.phase {
        Phase::Pending if running == rec.new_version => {
            rec.phase = Phase::PendingConfirm;
            rec.unconfirmed_starts = 1;
            file.install = Some(rec);
            (file, Startup::Nothing)
        }
        Phase::PendingConfirm if running == rec.new_version => {
            rec.unconfirmed_starts += 1;
            let verdict = if rec.unconfirmed_starts >= CRASH_STARTS {
                Startup::Rollback {
                    previous_version: rec.previous_version.clone(),
                    new_version: rec.new_version.clone(),
                }
            } else {
                Startup::Nothing
            };
            file.install = Some(rec);
            (file, verdict)
        }
        // The installer never took effect, or the person moved to another version by hand
        // (including back to `previous_version`): the record is stale.
        Phase::Pending | Phase::PendingConfirm => (file, Startup::Nothing),
        Phase::Ok | Phase::Dismissed => {
            file.install = Some(rec);
            (file, Startup::Nothing)
        }
    }
}

/// The new version has run long enough: this start counts as good.
pub fn confirm(mut file: StateFile, running: &str) -> StateFile {
    if let Some(rec) = file.install.as_mut() {
        if rec.phase == Phase::PendingConfirm && rec.new_version == running {
            rec.phase = Phase::Ok;
            rec.unconfirmed_starts = 0;
        }
    }
    file
}

/// Whether the manifest's version should be shown: not the running one, not a skipped one.
pub fn should_offer(candidate: &str, current: &str, skipped: Option<&str>) -> bool {
    candidate != current && skipped != Some(candidate)
}

pub fn skip_version(mut file: StateFile, version: &str) -> StateFile {
    file.skipped_version = Some(version.to_string());
    file
}

/// "Dismiss" on the rollback notice: it stays dismissed for this install.
pub fn dismiss_rollback(mut file: StateFile) -> StateFile {
    if let Some(rec) = file.install.as_mut() {
        if rec.phase == Phase::PendingConfirm {
            rec.phase = Phase::Dismissed;
        }
    }
    file
}

/// The pubkey the build injected, if it is a real one.
pub fn pubkey_usable(pubkey: &str) -> bool {
    let k = pubkey.trim();
    !k.is_empty() && k != PUBKEY_PLACEHOLDER
}

/// Linux packages other than AppImage are updated by the package manager.
fn platform_supported() -> bool {
    if cfg!(target_os = "linux") {
        return std::env::var_os("APPIMAGE").is_some();
    }
    true
}

pub fn load_state(dir: &Path) -> StateFile {
    std::fs::read_to_string(dir.join(STATE_FILE))
        .ok()
        .and_then(|raw| serde_json::from_str(&raw).ok())
        .unwrap_or_default()
}

pub fn save_state(dir: &Path, file: &StateFile) -> Result<(), String> {
    std::fs::create_dir_all(dir).map_err(|e| format!("create data dir: {e}"))?;
    let tmp = dir.join(format!("{STATE_FILE}.tmp"));
    let body = serde_json::to_string_pretty(file).map_err(|e| e.to_string())?;
    std::fs::write(&tmp, body).map_err(|e| format!("write update state: {e}"))?;
    std::fs::rename(&tmp, dir.join(STATE_FILE)).map_err(|e| format!("commit update state: {e}"))
}

// ------------------------------------------------------------ service

#[derive(Debug, Clone, Serialize)]
pub struct AvailableUpdate {
    pub version: String,
    pub notes: Option<String>,
    pub date: Option<String>,
}

struct Inner {
    file: StateFile,
    startup: Startup,
    available: Option<AvailableUpdate>,
    update: Option<tauri_plugin_updater::Update>,
    installing: bool,
    last_error: Option<String>,
}

pub struct UpdaterService {
    app: AppHandle,
    state: Arc<AppState>,
    dir: PathBuf,
    running: String,
    enabled: bool,
    inner: Mutex<Inner>,
}

static SERVICE: OnceLock<Arc<UpdaterService>> = OnceLock::new();

fn service() -> Option<&'static Arc<UpdaterService>> {
    SERVICE.get()
}

fn now_rfc3339() -> String {
    chrono::Utc::now().to_rfc3339()
}

impl UpdaterService {
    fn save(&self, inner: &Inner) {
        if let Err(e) = save_state(&self.dir, &inner.file) {
            tracing::warn!("update state: {e}");
        }
    }

    /// One manifest lookup. Never installs.
    pub async fn check(&self) -> Result<Option<AvailableUpdate>, String> {
        if !self.enabled {
            return Ok(None);
        }
        // Founder decision 4 (anonymous update-check count) is NOT made. If it is, this is the
        // one place to add an install ID or query field to the request, e.g. via
        // `.header(..)` here or a `{{...}}` variable in the endpoint. Until then: nothing extra.
        let updater = self.app.updater_builder().build().map_err(|e| e.to_string())?;
        let found = updater.check().await.map_err(|e| e.to_string())?;
        let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
        inner.last_error = None;
        let skipped = inner.file.skipped_version.clone();
        match found {
            Some(u) if should_offer(&u.version, &self.running, skipped.as_deref()) => {
                let info = AvailableUpdate {
                    version: u.version.clone(),
                    notes: u.body.clone(),
                    date: u
                        .date
                        .and_then(|d| chrono::DateTime::from_timestamp(d.unix_timestamp(), 0))
                        .map(|d| d.to_rfc3339()),
                };
                inner.available = Some(info.clone());
                inner.update = Some(u);
                Ok(Some(info))
            }
            _ => {
                inner.available = None;
                inner.update = None;
                Ok(None)
            }
        }
    }

    /// Downloads, verifies (the plugin checks the signature) and installs, then restarts.
    pub async fn install(&self) -> Result<(), String> {
        let (update, before) = {
            let mut inner = self.inner.lock().map_err(|e| e.to_string())?;
            if inner.installing {
                return Err("An update is already installing.".into());
            }
            let Some(update) = inner.update.clone() else {
                return Err("No update to install. Check for updates first.".into());
            };
            let before = inner.file.clone();
            inner.file = begin_install(before.clone(), &self.running, &update.version, &now_rfc3339());
            inner.installing = true;
            self.save(&inner);
            (update, before)
        };
        let result = update.download_and_install(|_, _| {}, || {}).await;
        match result {
            Ok(()) => {
                // Windows exits inside the installer; macOS and Linux relaunch here.
                self.state.setup.stop();
                self.app.restart();
            }
            Err(e) => {
                if let Ok(mut inner) = self.inner.lock() {
                    inner.file = before;
                    inner.installing = false;
                    inner.last_error = Some("The update could not be installed. Try again later.".into());
                    self.save(&inner);
                }
                Err(e.to_string())
            }
        }
    }

    fn status(&self) -> Value {
        let inner = self.inner.lock().ok();
        let (available, installing, rollback, error) = match inner.as_ref() {
            Some(i) => (
                i.available.clone(),
                i.installing,
                match &i.startup {
                    Startup::Rollback { previous_version, new_version }
                        if i.file.install.as_ref().is_some_and(|r| r.phase == Phase::PendingConfirm) =>
                    {
                        Some(json!({
                            "previous_version": previous_version,
                            "new_version": new_version,
                            "url": release_url(previous_version),
                        }))
                    }
                    _ => None,
                },
                i.last_error.clone(),
            ),
            None => (None, false, None, None),
        };
        json!({
            "enabled": self.enabled,
            "current_version": self.running,
            "auto_check": self.state.current_config().auto_check_updates,
            "available": available,
            "installing": installing,
            "rollback": rollback,
            "error": error,
        })
    }
}

/// Starts the launch bookkeeping and the background check loop. Call once from `setup`.
pub fn start(app: AppHandle, state: Arc<AppState>) {
    let running = app.package_info().version.to_string();
    let pubkey = app
        .config()
        .plugins
        .0
        .get("updater")
        .and_then(|v| v.get("pubkey"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let enabled = pubkey_usable(&pubkey) && platform_supported();
    let dir = state.data_dir.clone();

    let (file, startup) = on_startup(load_state(&dir), &running);
    if let Err(e) = save_state(&dir, &file) {
        tracing::warn!("update state: {e}");
    }
    let svc = Arc::new(UpdaterService {
        app,
        state,
        dir,
        running,
        enabled,
        inner: Mutex::new(Inner { file, startup, available: None, update: None, installing: false, last_error: None }),
    });
    if SERVICE.set(svc.clone()).is_err() {
        return;
    }

    let confirm_svc = svc.clone();
    tauri::async_runtime::spawn(async move {
        tokio::time::sleep(CONFIRM_AFTER).await;
        use tauri::Manager;
        if confirm_svc.app.get_webview_window("main").is_none() {
            return;
        }
        if let Ok(mut inner) = confirm_svc.inner.lock() {
            inner.file = confirm(std::mem::take(&mut inner.file), &confirm_svc.running);
            if inner.file.install.as_ref().is_some_and(|r| r.phase == Phase::Ok) {
                inner.startup = Startup::Nothing;
            }
            confirm_svc.save(&inner);
        }
    });

    if !enabled {
        tracing::info!("updater off (no release public key in this build, or unsupported package)");
        return;
    }
    tauri::async_runtime::spawn(async move {
        tokio::time::sleep(FIRST_CHECK_DELAY).await;
        loop {
            if svc.state.current_config().auto_check_updates {
                if let Err(e) = svc.check().await {
                    tracing::info!("update check failed: {e}");
                }
            }
            tokio::time::sleep(CHECK_EVERY).await;
        }
    });
}

// ------------------------------------------------------------ HTTP routes (page <-> app)

/// Merge into the gateway router (see `build_router`).
pub fn routes() -> Router<Arc<AppState>> {
    Router::new()
        .route("/_desktop/update/status", get(route_status))
        .route("/_desktop/update/check", post(route_check))
        .route("/_desktop/update/install", post(route_install))
        .route("/_desktop/update/skip", post(route_skip))
        .route("/_desktop/update/auto", post(route_auto))
        .route("/_desktop/update/rollback/open", post(route_rollback_open))
        .route("/_desktop/update/rollback/dismiss", post(route_rollback_dismiss))
}

pub(crate) fn guard(state: &AppState, headers: &HeaderMap, write: bool) -> Option<Response> {
    let ok = is_authorized(state, headers)
        && (!write || headers.get("x-shiel-update").and_then(|v| v.to_str().ok()) == Some("1"));
    if !ok {
        return Some((StatusCode::FORBIDDEN, "Forbidden").into_response());
    }
    if write {
        if let Some(origin) = headers.get(header::ORIGIN) {
            let expected = headers.get(header::HOST).and_then(|h| h.to_str().ok()).map(|h| format!("http://{h}"));
            if origin.to_str().ok() != expected.as_deref() {
                return Some((StatusCode::FORBIDDEN, "Forbidden").into_response());
            }
        }
    }
    None
}

fn off_status() -> Json<Value> {
    Json(json!({"enabled": false, "available": null, "rollback": null, "installing": false}))
}

fn fail(code: StatusCode, msg: &str) -> Response {
    (code, Json(json!({"error": msg}))).into_response()
}

async fn route_status(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = guard(&state, &headers, false) {
        return r;
    }
    match service() {
        Some(s) => Json(s.status()).into_response(),
        None => off_status().into_response(),
    }
}

/// The `updater_check` of the brief: `{available, version, notes, date}`.
async fn route_check(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = guard(&state, &headers, true) {
        return r;
    }
    let Some(s) = service() else { return Json(json!({"available": false})).into_response() };
    match s.check().await {
        Ok(Some(u)) => Json(json!({"available": true, "version": u.version, "notes": u.notes, "date": u.date})).into_response(),
        Ok(None) => Json(json!({"available": false})).into_response(),
        Err(e) => {
            tracing::info!("update check failed: {e}");
            fail(StatusCode::BAD_GATEWAY, "Couldn't check for updates. Try again later.")
        }
    }
}

/// The `updater_install` of the brief. Returns only if the install failed (success restarts).
async fn route_install(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = guard(&state, &headers, true) {
        return r;
    }
    let Some(s) = service() else { return fail(StatusCode::SERVICE_UNAVAILABLE, "Updates are off in this build.") };
    match s.install().await {
        Ok(()) => Json(json!({"ok": true})).into_response(),
        Err(e) => {
            tracing::warn!("update install failed: {e}");
            fail(StatusCode::BAD_GATEWAY, "The update could not be installed. Try again later.")
        }
    }
}

#[derive(Deserialize)]
struct VersionBody {
    version: String,
}

async fn route_skip(State(state): State<Arc<AppState>>, headers: HeaderMap, Json(body): Json<VersionBody>) -> Response {
    if let Some(r) = guard(&state, &headers, true) {
        return r;
    }
    let Some(s) = service() else { return fail(StatusCode::SERVICE_UNAVAILABLE, "Updates are off in this build.") };
    if !valid_version(&body.version) {
        return fail(StatusCode::BAD_REQUEST, "Invalid version");
    }
    if let Ok(mut inner) = s.inner.lock() {
        inner.file = skip_version(std::mem::take(&mut inner.file), &body.version);
        if inner.available.as_ref().is_some_and(|a| a.version == body.version) {
            inner.available = None;
            inner.update = None;
        }
        s.save(&inner);
    }
    Json(json!({"ok": true})).into_response()
}

#[derive(Deserialize)]
struct AutoBody {
    enabled: bool,
}

async fn route_auto(State(state): State<Arc<AppState>>, headers: HeaderMap, Json(body): Json<AutoBody>) -> Response {
    if let Some(r) = guard(&state, &headers, true) {
        return r;
    }
    match state.update_config(|c| c.auto_check_updates = body.enabled) {
        Ok(c) => Json(json!({"ok": true, "auto_check": c.auto_check_updates})).into_response(),
        Err(e) => fail(StatusCode::INTERNAL_SERVER_ERROR, &e),
    }
}

async fn route_rollback_open(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = guard(&state, &headers, true) {
        return r;
    }
    let Some(s) = service() else { return fail(StatusCode::SERVICE_UNAVAILABLE, "Updates are off in this build.") };
    // The URL is built here from the recorded version; the page never supplies one.
    let url = s
        .inner
        .lock()
        .ok()
        .and_then(|i| i.file.install.as_ref().and_then(|r| release_url(&r.previous_version)));
    let Some(url) = url else { return fail(StatusCode::NOT_FOUND, "No earlier version recorded.") };
    let _ = tauri_plugin_opener::OpenerExt::opener(&s.app).open_url(url, None::<&str>);
    Json(json!({"ok": true})).into_response()
}

async fn route_rollback_dismiss(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = guard(&state, &headers, true) {
        return r;
    }
    if let Some(s) = service() {
        if let Ok(mut inner) = s.inner.lock() {
            inner.file = dismiss_rollback(std::mem::take(&mut inner.file));
            inner.startup = Startup::Nothing;
            s.save(&inner);
        }
    }
    Json(json!({"ok": true})).into_response()
}


#[cfg(test)]
mod tests {
    use super::*;

    fn installed() -> StateFile {
        begin_install(StateFile::default(), "0.1.0-beta.3", "0.1.0-beta.4", "2026-12-10T00:00:00Z")
    }

    #[test]
    fn happy_path_pending_to_ok() {
        let f = installed();
        assert_eq!(f.install.as_ref().unwrap().phase, Phase::Pending);
        let (f, v) = on_startup(f, "0.1.0-beta.4");
        assert_eq!(v, Startup::Nothing);
        let r = f.install.as_ref().unwrap();
        assert_eq!((r.phase, r.unconfirmed_starts), (Phase::PendingConfirm, 1));
        let f = confirm(f, "0.1.0-beta.4");
        assert_eq!(f.install.as_ref().unwrap().phase, Phase::Ok);
        // later starts leave a confirmed install alone
        let (f, v) = on_startup(f, "0.1.0-beta.4");
        assert_eq!(v, Startup::Nothing);
        assert_eq!(f.install.unwrap().phase, Phase::Ok);
    }

    #[test]
    fn second_unconfirmed_start_suggests_rollback() {
        let (f, _) = on_startup(installed(), "0.1.0-beta.4");
        let (f, v) = on_startup(f, "0.1.0-beta.4");
        assert_eq!(
            v,
            Startup::Rollback { previous_version: "0.1.0-beta.3".into(), new_version: "0.1.0-beta.4".into() }
        );
        // still pending_confirm until confirmed or dismissed, so the next start shows it again
        let (f, v) = on_startup(f, "0.1.0-beta.4");
        assert!(matches!(v, Startup::Rollback { .. }));
        let f = dismiss_rollback(f);
        assert_eq!(f.install.as_ref().unwrap().phase, Phase::Dismissed);
        let (_, v) = on_startup(f, "0.1.0-beta.4");
        assert_eq!(v, Startup::Nothing);
    }

    #[test]
    fn confirm_ignores_other_versions_and_phases() {
        let f = confirm(installed(), "0.1.0-beta.4");
        assert_eq!(f.install.as_ref().unwrap().phase, Phase::Pending);
        let (f, _) = on_startup(installed(), "0.1.0-beta.4");
        let f = confirm(f, "0.1.0-beta.3");
        assert_eq!(f.install.unwrap().phase, Phase::PendingConfirm);
    }

    #[test]
    fn stale_record_is_dropped() {
        // installer never took effect: still on the old version
        let (f, v) = on_startup(installed(), "0.1.0-beta.3");
        assert_eq!((f.install, v), (None, Startup::Nothing));
        // person went back by hand after a bad update
        let (f, _) = on_startup(installed(), "0.1.0-beta.4");
        let (f, v) = on_startup(f, "0.1.0-beta.3");
        assert_eq!((f.install, v), (None, Startup::Nothing));
    }

    #[test]
    fn no_record_means_nothing() {
        let (f, v) = on_startup(StateFile::default(), "1.0.0");
        assert_eq!((f, v), (StateFile::default(), Startup::Nothing));
    }

    #[test]
    fn skipped_version_is_not_offered_and_survives_installs() {
        assert!(should_offer("1.2.0", "1.1.0", None));
        assert!(!should_offer("1.1.0", "1.1.0", None));
        assert!(!should_offer("1.2.0", "1.1.0", Some("1.2.0")));
        assert!(should_offer("1.3.0", "1.1.0", Some("1.2.0")));
        let f = skip_version(StateFile::default(), "1.2.0");
        let f = begin_install(f, "1.1.0", "1.3.0", "t");
        assert_eq!(f.skipped_version.as_deref(), Some("1.2.0"));
    }

    #[test]
    fn release_url_only_for_release_like_versions() {
        assert_eq!(
            release_url("0.1.0-beta.3").as_deref(),
            Some("https://github.com/shiel-app/shiel-app/releases/tag/v0.1.0-beta.3")
        );
        assert_eq!(release_url("v1.0.0").as_deref(), Some("https://github.com/shiel-app/shiel-app/releases/tag/v1.0.0"));
        assert_eq!(release_url("1.0/../x"), None);
        assert_eq!(release_url("1.0.0?x=1"), None);
        assert_eq!(release_url(""), None);
    }

    #[test]
    fn placeholder_or_empty_pubkey_disables_updates() {
        assert!(!pubkey_usable(PUBKEY_PLACEHOLDER));
        assert!(!pubkey_usable("  "));
        assert!(pubkey_usable("dW50cnVzdGVkIGNvbW1lbnQ6IG1pbmlzaWduIHB1YmxpYyBrZXk6"));
    }

    #[test]
    fn state_file_round_trips_and_survives_garbage() {
        let dir = tempfile::tempdir().unwrap();
        assert_eq!(load_state(dir.path()), StateFile::default());
        let f = skip_version(installed(), "9.9.9");
        save_state(dir.path(), &f).unwrap();
        assert_eq!(load_state(dir.path()), f);
        let raw = std::fs::read_to_string(dir.path().join(STATE_FILE)).unwrap();
        assert!(raw.contains("\"state\": \"pending\""));
        assert!(raw.contains("previous_version"));
        std::fs::write(dir.path().join(STATE_FILE), "{not json").unwrap();
        assert_eq!(load_state(dir.path()), StateFile::default());
    }

    #[tokio::test]
    async fn routes_need_the_gateway_cookie_and_report_off_without_a_service() {
        use axum::body::Body;
        use axum::http::Request;
        use tower::ServiceExt;
        let dir = tempfile::tempdir().unwrap();
        let state = AppState::new(dir.path().into(), dir.path().into()).unwrap();
        let app = routes().with_state(state.clone());
        let res = app
            .clone()
            .oneshot(Request::builder().uri("/_desktop/update/status").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::FORBIDDEN);
        let cookie = format!("{}={}", "shiel_desktop", state.auth_token);
        let res = app
            .clone()
            .oneshot(Request::builder().uri("/_desktop/update/status").header(header::COOKIE, &cookie).body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::OK);
        // POST without the custom header is refused even with the cookie
        let res = app
            .oneshot(Request::builder().method("POST").uri("/_desktop/update/check").header(header::COOKIE, &cookie).body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(res.status(), StatusCode::FORBIDDEN);
    }
}
