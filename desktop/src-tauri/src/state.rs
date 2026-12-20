use crate::config::DesktopConfig;
use crate::db::MirrorDb;
use crate::setup::SetupManager;
use rand::RngCore;
use serde::{Deserialize, Serialize};
use std::path::PathBuf;
use std::sync::{Arc, RwLock};
use std::time::Duration;
use tokio::sync::Notify;

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct RuntimeStatus {
    pub connected: bool,
    pub auth_required: bool,
    pub syncing: bool,
    pub last_error: Option<String>,
    pub model_name: Option<String>,
}

pub struct AppState {
    pub data_dir: PathBuf,
    pub static_dir: PathBuf,
    pub auth_token: String,
    pub config: RwLock<DesktopConfig>,
    pub db: RwLock<MirrorDb>,
    pub runtime: RwLock<RuntimeStatus>,
    pub http: reqwest::Client,
    pub http_stream: reqwest::Client,
    pub sync_notify: Arc<Notify>,
    pub setup: Arc<SetupManager>,
    pub app_handle: RwLock<Option<tauri::AppHandle>>,
    pub terminal: crate::terminal::TerminalManager,
    pub local_code: crate::local_code::LocalCodeService,
}

impl AppState {
    pub fn new(data_dir: PathBuf, static_dir: PathBuf) -> Result<Arc<Self>, String> {
        Self::with_resource_dir(data_dir, static_dir, None)
    }

    pub fn with_resource_dir(
        data_dir: PathBuf,
        static_dir: PathBuf,
        resource_dir: Option<PathBuf>,
    ) -> Result<Arc<Self>, String> {
        let cfg = DesktopConfig::load(&data_dir);
        let mirror_dir = cfg.mirror_dir(&data_dir);
        let db = MirrorDb::open(&mirror_dir, cfg.blob_cache_mb)?;

        let mut token_bytes = [0u8; 32];
        rand::thread_rng().fill_bytes(&mut token_bytes);
        let auth_token = hex::encode(token_bytes);

        let http = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(6))
            .timeout(Duration::from_secs(30))
            .user_agent("ShielDesktop/0.1")
            .build()
            .map_err(|e| format!("http client: {e}"))?;

        let http_stream = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(6))
            .user_agent("ShielDesktop/0.1")
            .build()
            .map_err(|e| format!("stream client: {e}"))?;

        Ok(Arc::new(Self {
            local_code: crate::local_code::LocalCodeService::new(data_dir.join("local-code")),
            data_dir,
            static_dir,
            auth_token,
            config: RwLock::new(cfg),
            db: RwLock::new(db),
            runtime: RwLock::new(RuntimeStatus::default()),
            http,
            http_stream,
            sync_notify: Arc::new(Notify::new()),
            setup: SetupManager::new(resource_dir),
            app_handle: RwLock::new(None),
            terminal: crate::terminal::TerminalManager::default(),
        }))
    }

    pub fn current_config(&self) -> DesktopConfig {
        self.config.read().map(|g| g.clone()).unwrap_or_default()
    }

    pub fn current_db(&self) -> MirrorDb {
        self.db.read().expect("db lock").clone()
    }

    pub fn current_runtime(&self) -> RuntimeStatus {
        self.runtime.read().map(|g| g.clone()).unwrap_or_default()
    }

    pub fn set_app_handle(&self, handle: tauri::AppHandle) {
        if let Ok(mut g) = self.app_handle.write() {
            *g = Some(handle);
        }
    }

    pub fn app_handle(&self) -> Option<tauri::AppHandle> {
        self.app_handle.read().ok().and_then(|g| g.clone())
    }

    /// Update desktop config, persist it, and swap the SQLite mirror if server/account namespace changed.
    pub fn update_config<F>(&self, f: F) -> Result<DesktopConfig, String>
    where
        F: FnOnce(&mut DesktopConfig),
    {
        let (old_ns, updated) = {
            let mut cfg = self.config.write().map_err(|e| e.to_string())?;
            let old_ns = cfg.namespace_key();
            let old_url = cfg.server_url.clone();
            let old_cookie = cfg.cookie_header.clone();
            f(&mut cfg);
            // A session cookie belongs to the origin that issued it. Pointing at another server
            // without storing a new cookie must not carry the old one along.
            if cfg.server_url != old_url && cfg.cookie_header == old_cookie {
                cfg.cookie_header = None;
            }
            cfg.save(&self.data_dir)?;
            (old_ns, cfg.clone())
        };
        let new_ns = updated.namespace_key();
        if old_ns != new_ns {
            let new_db = MirrorDb::open(&updated.mirror_dir(&self.data_dir), updated.blob_cache_mb)?;
            if let Ok(mut g) = self.db.write() {
                *g = new_db;
            }
        } else {
            self.current_db().set_max_blob_mb(updated.blob_cache_mb);
        }
        Ok(updated)
    }

    pub fn trigger_sync(&self) {
        self.sync_notify.notify_one();
    }
}
