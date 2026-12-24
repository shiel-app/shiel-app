//! "Update the server too": Shiel Desktop updates itself, but the Shiel server it installed on this computer
//! only moves when `shiel update` runs. When the app is newer than that server, `ui/updater.js` offers to run
//! it for the app's version. Nothing runs without the click.
//!
//! Routes (desktop auth; POST also needs `x-shiel-update: 1`):
//! * `GET /_desktop/server-update` -> `{"offer": {"server_version", "app_version"} | null}`
//! * `POST /_desktop/server-update` runs `shiel update --version v<app version>`; output goes to
//!   `<parent of app dir>/.<app dir name>.update.log`.
//!
//! Never offered for: a remote server; a server Desktop didn't install (no `.<name>.bootstrap.log`, which only
//! Desktop's bootstrap writes); a developer checkout (no `.shiel-ref`, or a full git clone); a server that is
//! the same version or newer. Equal versions with different code can't be told apart, so nothing is offered.

use crate::{config::DesktopConfig, state::AppState, updater::guard};
use axum::{
    extract::State,
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
    Json, Router,
};
use serde_json::json;
use std::{
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
};

const APP_VERSION: &str = env!("CARGO_PKG_VERSION");
static RUNNING: AtomicBool = AtomicBool::new(false);

/// The server's config folder, as `hostos.config_dir()` finds it.
fn config_dir() -> Option<PathBuf> {
    if let Some(d) = std::env::var_os("SHIEL_CONFIG_DIR").filter(|d| !d.is_empty()) {
        return Some(PathBuf::from(d));
    }
    let base = std::env::var_os("XDG_CONFIG_HOME")
        .filter(|d| cfg!(target_os = "linux") && !d.is_empty())
        .map(PathBuf::from)
        .or_else(|| dirs::home_dir().map(|h| h.join(".config")))?;
    let (new, old) = (base.join("shiel"), base.join("qwen4"));
    Some(if !new.is_dir() && old.is_dir() { old } else { new })
}

/// The installed server's version, when it is one this app should offer to update.
pub fn outdated_server(app_dir: &Path, cfg: &DesktopConfig, config_dir: &Path, app_version: &str) -> Option<String> {
    if !cfg.server_is_local() {
        return None;
    }
    // the app must be connected to this install's port, not some other server on this computer
    let port = std::fs::read_to_string(config_dir.join("webui.json"))
        .ok()
        .and_then(|raw| serde_json::from_str::<serde_json::Value>(&raw).ok())
        .and_then(|v| v.get("port").and_then(|p| p.as_u64()))
        .unwrap_or(8090);
    if url::Url::parse(&cfg.server_url).ok()?.port_or_known_default().map(u64::from) != Some(port) {
        return None;
    }
    let installed_by_desktop = crate::setup::bootstrap_lock_paths(app_dir).2.is_file();
    let git = app_dir.join(".git");
    let release_install = app_dir.join(".shiel-ref").is_file() && (!git.exists() || git.join("shallow").is_file());
    if !installed_by_desktop || !release_install || !app_dir.join("shielctl.py").is_file() {
        return None;
    }
    let server = std::fs::read_to_string(app_dir.join("VERSION")).ok()?.trim().to_string();
    (semver::Version::parse(app_version).ok()? > semver::Version::parse(&server).ok()?).then_some(server)
}

fn offer(state: &AppState) -> Option<(PathBuf, PathBuf, String)> {
    let app_dir = state.setup.existing_app_dir()?;
    let python = crate::setup::venv_python(&app_dir)?;
    let server = outdated_server(&app_dir, &state.current_config(), &config_dir()?, APP_VERSION)?;
    Some((app_dir, python, server))
}

/// Run `shiel update` for this app's version. The error is the last line it printed.
fn run_update(app_dir: &Path, python: &Path) -> Result<(), String> {
    let log = crate::setup::bootstrap_lock_paths(app_dir).2.with_file_name(format!(
        ".{}.update.log",
        app_dir.file_name().map(|n| n.to_string_lossy()).unwrap_or_default()
    ));
    let out = std::fs::File::create(&log).map_err(|e| e.to_string())?;
    let err = out.try_clone().map_err(|e| e.to_string())?;
    let mut cmd = Command::new(python);
    cmd.arg("-I")
        .arg(app_dir.join("shielctl.py"))
        .args(["update", "--version", &format!("v{APP_VERSION}")])
        .current_dir(app_dir)
        .stdin(Stdio::null())
        .stdout(out)
        .stderr(err);
    crate::setup::no_console_window(&mut cmd);
    if cmd.status().map_err(|e| e.to_string())?.success() {
        return Ok(());
    }
    let text = std::fs::read_to_string(&log).unwrap_or_default();
    Err(text.lines().rev().find(|l| !l.trim().is_empty()).unwrap_or("").to_string())
}

pub fn routes() -> Router<Arc<AppState>> {
    Router::new().route("/_desktop/server-update", get(route_status).post(route_run))
}

async fn route_status(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = guard(&state, &headers, false) {
        return r;
    }
    let offer = offer(&state).map(|(_, _, server)| json!({"server_version": server, "app_version": APP_VERSION}));
    Json(json!({ "offer": offer })).into_response()
}

async fn route_run(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = guard(&state, &headers, true) {
        return r;
    }
    let fail = |code: StatusCode, msg: &str| (code, Json(json!({ "error": msg }))).into_response();
    let Some((app_dir, python, _)) = offer(&state) else {
        return fail(StatusCode::CONFLICT, "There is no server update to install.");
    };
    if RUNNING.swap(true, Ordering::SeqCst) {
        return fail(StatusCode::CONFLICT, "The server is already updating.");
    }
    let result = tokio::task::spawn_blocking(move || run_update(&app_dir, &python)).await;
    RUNNING.store(false, Ordering::SeqCst);
    match result {
        Ok(Ok(())) => {
            state.trigger_sync();
            Json(json!({"ok": true})).into_response()
        }
        other => {
            tracing::warn!("server update failed: {other:?}");
            fail(StatusCode::BAD_GATEWAY, "The server update didn't finish. Run shiel update in a terminal.")
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn install(root: &Path, version: &str) -> PathBuf {
        let app = root.join("shiel-app");
        std::fs::create_dir_all(&app).unwrap();
        std::fs::write(app.join("VERSION"), format!("{version}\n")).unwrap();
        std::fs::write(app.join("shielctl.py"), "").unwrap();
        std::fs::write(app.join(".shiel-ref"), "v1\n").unwrap();
        std::fs::write(root.join(".shiel-app.bootstrap.log"), "").unwrap();
        app
    }

    fn cfg(url: &str) -> DesktopConfig {
        DesktopConfig { server_url: url.into(), ..Default::default() }
    }

    #[test]
    fn offered_only_for_an_older_server_this_app_installed_here() {
        let tmp = tempfile::tempdir().unwrap();
        let (root, conf) = (tmp.path(), tmp.path().join("cfg"));
        let app = install(root, "0.1.0-beta.3");
        let local = cfg("http://127.0.0.1:8090");
        let check = |c: &DesktopConfig, v: &str| outdated_server(&app, c, &conf, v);

        assert_eq!(check(&local, "0.1.0-beta.4").as_deref(), Some("0.1.0-beta.3"));
        assert!(check(&local, "0.1.0-beta.10").is_some());
        assert!(check(&local, "0.1.0").is_some());
        assert!(check(&local, "0.1.0-beta.3").is_none(), "same version");
        assert!(check(&local, "0.1.0-beta.2").is_none(), "never a downgrade");
        assert!(check(&cfg("https://chat.example.com"), "0.2.0").is_none(), "remote server");
        assert!(check(&cfg("http://127.0.0.1:8093"), "0.2.0").is_none(), "another local server");

        std::fs::create_dir(app.join(".git")).unwrap();
        assert!(check(&local, "0.2.0").is_none(), "developer checkout");
        std::fs::write(app.join(".git").join("shallow"), "").unwrap();
        assert!(check(&local, "0.2.0").is_some(), "installer's shallow clone");

        std::fs::remove_file(root.join(".shiel-app.bootstrap.log")).unwrap();
        assert!(check(&local, "0.2.0").is_none(), "not installed by Shiel Desktop");
    }
}
