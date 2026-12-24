use serde::Serialize;
use std::fs::File;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use tokio::sync::watch;

/// Stdlib-only files the setup wizard needs. Shiel Desktop bundles them under `<resources>/wizard/`
/// (see tauri.conf.json "resources") so the wizard can open before Shiel itself is downloaded.
pub const WIZARD_FILES: &[&str] = &[
    "setup_server.py",
    "setup_apply.py",
    "setup_plan.py",
    "engine_bench.py",
    "hwprobe.py",
    "hostos.py",
    "filepicker.py",
    "gguf_header.py",
    "lora_gguf.py",
    "engine_scan.py",
    "radiance_fetch.py",
    "catalog.json",
];

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum SetupPhase {
    Idle,
    Bootstrapping,
    Starting,
    Ready,
    Error,
}

/// State of Shiel's own runtime (repo + private venv) — prepared in the background while the
/// wizard is already open. The wizard's "Prepare Shiel runtime" install step waits for it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RuntimeState {
    Unknown,
    Missing,
    Bootstrapping,
    Ready,
    Failed,
}

#[derive(Debug, Clone, Serialize)]
pub struct SetupSnapshot {
    pub phase: SetupPhase,
    pub message: String,
    pub error: Option<String>,
    pub ready: bool,
    pub port: Option<u16>,
    pub logs: Vec<String>,
    pub runtime: RuntimeState,
    pub runtime_message: String,
    pub runtime_error: Option<String>,
}

impl Default for SetupSnapshot {
    fn default() -> Self {
        Self {
            phase: SetupPhase::Idle,
            message: String::new(),
            error: None,
            ready: false,
            port: None,
            logs: Vec::new(),
            runtime: RuntimeState::Unknown,
            runtime_message: String::new(),
            runtime_error: None,
        }
    }
}

struct ActiveProcess {
    port: u16,
    token: String,
    child: Child,
}

/// Where to run `setup_server.py` from.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WizardLaunch {
    /// Real Shiel install dir (may not exist yet).
    pub app_dir: PathBuf,
    /// Directory containing `setup_server.py` (the app dir, or the bundled `wizard/` resources).
    pub wizard_dir: PathBuf,
    /// Some(static dir) when running from the bundle.
    pub static_dir: Option<PathBuf>,
    /// True when the app dir has no venv yet (runtime bootstrap needed before installing).
    pub needs_bootstrap: bool,
}

/// Manages Shiel's first-run setup:
///   * runs `setup_server.py --port 0 --json-ready` as a managed child behind Tauri's loopback
///     gateway as soon as any Python 3.11+ exists (the wizard is stdlib-only), from the app dir
///     or from the copy bundled in Tauri resources, and
///   * prepares Shiel's own runtime (`install.sh --bootstrap-only` / `install.ps1 -BootstrapOnly`)
///     concurrently on a background thread. Only when no Python 3.11+ exists at all do we fall
///     back to the old serial bootstrap-then-spawn (uv provides the interpreter).
pub struct SetupManager {
    resource_dir: Option<PathBuf>,
    app_dir_override: Option<PathBuf>,
    snapshot: RwLock<SetupSnapshot>,
    version: watch::Sender<u64>,
    active: Mutex<Option<ActiveProcess>>,
    /// The user asked for setup (not just a pre-warm): the runtime bootstrap may start.
    want_bootstrap: AtomicBool,
    bootstrap_running: AtomicBool,
    launching: AtomicBool,
}

impl SetupManager {
    pub fn new(resource_dir: Option<PathBuf>) -> Arc<Self> {
        Self::with_app_dir(resource_dir, None)
    }

    /// `app_dir_override` pins the install dir (tests / benchmarks); otherwise it is resolved from
    /// `$SHIEL_APP_DIR`, the dev checkout, then the standard per-user location.
    pub fn with_app_dir(resource_dir: Option<PathBuf>, app_dir_override: Option<PathBuf>) -> Arc<Self> {
        let (version, _) = watch::channel(0u64);
        Arc::new(Self {
            resource_dir,
            app_dir_override,
            snapshot: RwLock::new(SetupSnapshot::default()),
            version,
            active: Mutex::new(None),
            want_bootstrap: AtomicBool::new(false),
            bootstrap_running: AtomicBool::new(false),
            launching: AtomicBool::new(false),
        })
    }

    pub fn snapshot(&self) -> SetupSnapshot {
        self.snapshot.read().map(|g| g.clone()).unwrap_or_default()
    }

    /// Receiver that ticks whenever the snapshot changes (used by `/_desktop/setup/stream`).
    pub fn subscribe(&self) -> watch::Receiver<u64> {
        self.version.subscribe()
    }

    fn mutate(&self, f: impl FnOnce(&mut SetupSnapshot)) {
        if let Ok(mut s) = self.snapshot.write() {
            f(&mut s);
        }
        self.version.send_modify(|v| *v = v.wrapping_add(1));
    }

    /// Return `(port, token)` if `setup_server.py` is currently alive and ready.
    pub fn endpoint(&self) -> Option<(u16, String)> {
        let mut guard = self.active.lock().ok()?;
        let proc = guard.as_mut()?;
        match proc.child.try_wait() {
            Ok(Some(_)) => {
                *guard = None;
                drop(guard);
                self.set_state(SetupPhase::Idle, "Setup server exited.", None, None);
                None
            }
            Ok(None) | Err(_) => Some((proc.port, proc.token.clone())),
        }
    }

    fn set_state(&self, phase: SetupPhase, message: impl Into<String>, error: Option<String>, port: Option<u16>) {
        let message = message.into();
        self.mutate(|s| {
            s.ready = phase == SetupPhase::Ready && port.is_some();
            s.phase = phase;
            s.message = message;
            s.error = error;
            s.port = port;
        });
    }

    fn set_runtime(&self, state: RuntimeState, message: impl Into<String>, error: Option<String>) {
        let message = message.into();
        self.mutate(|s| {
            s.runtime = state;
            s.runtime_message = message;
            s.runtime_error = error;
        });
    }

    fn push_log(&self, line: impl Into<String>) {
        let text = line.into();
        if text.trim().is_empty() {
            return;
        }
        self.mutate(|s| {
            s.logs.push(text);
            if s.logs.len() > 80 {
                let drop_n = s.logs.len() - 80;
                s.logs.drain(0..drop_n);
            }
        });
    }

    pub fn stop(&self) {
        if let Ok(mut guard) = self.active.lock() {
            if let Some(mut proc) = guard.take() {
                let _ = proc.child.kill();
                let _ = proc.child.wait();
            }
        }
        // A running runtime bootstrap is left to finish: killing uv/pip mid-way only wastes work,
        // and install.sh's lock/status files let the next run pick up cleanly either way.
        self.want_bootstrap.store(false, Ordering::SeqCst);
        self.set_state(SetupPhase::Idle, "", None, None);
    }

    /// Stop a wizard that was only pre-warmed (e.g. the user connected to a server instead).
    pub fn stop_if_prewarmed(&self) {
        if !self.want_bootstrap.load(Ordering::SeqCst) && self.endpoint().is_some() {
            self.stop();
        }
    }

    /// User clicked "Set up this computer": open the wizard (if not already open) and start
    /// preparing Shiel's runtime in the background. Idempotent.
    pub fn launch(self: &Arc<Self>) -> SetupSnapshot {
        self.want_bootstrap.store(true, Ordering::SeqCst);
        self.launch_inner()
    }

    /// Start the wizard server in the background without downloading anything, so a later
    /// `launch()` lands on a ready wizard. Does nothing visible when no Python 3.11+ exists (that
    /// path needs a bootstrap, which waits for the user's click).
    pub fn prewarm(self: &Arc<Self>) {
        let _ = self.launch_inner();
    }

    fn launch_inner(self: &Arc<Self>) -> SetupSnapshot {
        if self.endpoint().is_some() {
            if self.want_bootstrap.load(Ordering::SeqCst) {
                self.ensure_bootstrap();
            }
            return self.snapshot();
        }
        if self.launching.swap(true, Ordering::SeqCst) {
            // Already starting; the launching thread checks `want_bootstrap` once the wizard is up.
            return self.snapshot();
        }
        self.mutate(|s| {
            s.logs.clear();
            s.error = None;
            s.port = None;
            s.ready = false;
            s.phase = SetupPhase::Starting;
            s.message = "Opening the Setup Wizard…".into();
        });

        let mgr = Arc::clone(self);
        std::thread::spawn(move || {
            let res = mgr.run_launch();
            mgr.launching.store(false, Ordering::SeqCst);
            match res {
                Ok(()) => {
                    if mgr.want_bootstrap.load(Ordering::SeqCst) {
                        if mgr.endpoint().is_some() {
                            mgr.ensure_bootstrap();
                        } else {
                            // The user clicked while a pre-warm was finding nothing to run
                            // (no Python 3.11+): go again, now allowed to bootstrap.
                            let _ = mgr.launch_inner();
                        }
                    }
                }
                Err(err) => {
                    mgr.push_log(format!("error: {err}"));
                    mgr.set_state(SetupPhase::Error, "Setup could not start.", Some(err), None);
                }
            }
        });

        self.snapshot()
    }

    fn default_install_dir() -> PathBuf {
        if let Ok(over) = std::env::var("SHIEL_APP_DIR") {
            if !over.trim().is_empty() {
                return PathBuf::from(over);
            }
        }
        #[cfg(target_os = "windows")]
        {
            dirs::data_local_dir()
                .unwrap_or_else(|| PathBuf::from("."))
                .join("Shiel")
                .join("app")
        }
        #[cfg(not(target_os = "windows"))]
        {
            dirs::home_dir()
                .unwrap_or_else(|| PathBuf::from("."))
                .join(".local")
                .join("share")
                .join("shiel-app")
        }
    }

    fn dev_root() -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..").join("..")
    }

    fn resolve_existing_app_dir(&self) -> Option<PathBuf> {
        if let Some(ref d) = self.app_dir_override {
            return Some(d.clone()).filter(|d| has_shiel_checkout(d));
        }
        let mut candidates = Vec::new();
        if let Ok(over) = std::env::var("SHIEL_APP_DIR") {
            if !over.trim().is_empty() {
                candidates.push(PathBuf::from(over));
            }
        }
        // Development repo root (when running `npm run dev` from desktop/); a release build must
        // not look in the build machine's checkout
        if cfg!(debug_assertions) {
            candidates.push(Self::dev_root());
        }
        // Standard user install dir
        candidates.push(Self::default_install_dir());
        candidates.into_iter().find(|d| has_shiel_checkout(d))
    }

    /// The Shiel install on this computer, if there is one.
    pub fn existing_app_dir(&self) -> Option<PathBuf> {
        self.resolve_existing_app_dir()
    }

    /// The install dir the bootstrap targets: an existing checkout, else the default location.
    fn target_app_dir(&self) -> PathBuf {
        self.resolve_existing_app_dir()
            .or_else(|| self.app_dir_override.clone())
            .unwrap_or_else(Self::default_install_dir)
    }

    fn bundled_wizard_dir(&self) -> Option<PathBuf> {
        let dir = self.resource_dir.as_ref()?.join("wizard");
        has_wizard_files(&dir).then_some(dir)
    }

    fn bundled_static_dir(&self) -> Option<PathBuf> {
        let dir = self.resource_dir.as_ref()?.join("static");
        dir.join("setup.html").is_file().then_some(dir)
    }

    /// Decide where to run the wizard from: the app dir when it has the wizard files, else the
    /// copy bundled in Tauri resources. None when neither exists.
    pub fn plan_launch(&self) -> Option<WizardLaunch> {
        let app_dir = self.target_app_dir();
        let needs_bootstrap = venv_python(&app_dir).is_none();
        if has_wizard_files(&app_dir) && app_dir.join("static").join("setup.html").is_file() {
            return Some(WizardLaunch {
                wizard_dir: app_dir.clone(),
                app_dir,
                static_dir: None,
                needs_bootstrap,
            });
        }
        let wizard_dir = self.bundled_wizard_dir()?;
        Some(WizardLaunch {
            app_dir,
            static_dir: self.bundled_static_dir(),
            wizard_dir,
            needs_bootstrap,
        })
    }

    fn resolve_bootstrap_script(&self) -> Option<PathBuf> {
        let script_name = if cfg!(target_os = "windows") {
            "install.ps1"
        } else {
            "install.sh"
        };
        let mut dirs_to_check = Vec::new();
        if let Some(ref res) = self.resource_dir {
            dirs_to_check.push(res.clone());
        }
        if self.app_dir_override.is_none() && cfg!(debug_assertions) {
            dirs_to_check.push(Self::dev_root());
        }
        dirs_to_check.push(self.target_app_dir());
        dirs_to_check
            .into_iter()
            .map(|d| d.join(script_name))
            .find(|c| c.is_file())
    }

    fn run_launch(&self) -> Result<(), String> {
        let plan = self.plan_launch();
        let python = plan
            .as_ref()
            .and_then(|p| venv_python(&p.app_dir).or_else(system_python));

        if let (Some(plan), Some(py)) = (plan, python) {
            if plan.needs_bootstrap {
                self.set_runtime(
                    RuntimeState::Missing,
                    "Shiel's runtime will be prepared in the background.",
                    None,
                );
            } else if runtime_ready(&plan.app_dir) {
                self.set_runtime(RuntimeState::Ready, "Shiel runtime is installed.", None);
            }
            return self.spawn_wizard(&py, &plan);
        }

        // Fallback: no Python 3.11+ on this machine (or no wizard files anywhere) — bootstrap first
        // (uv installs a Python), then run the wizard from the freshly prepared app dir.
        if !self.want_bootstrap.load(Ordering::SeqCst) {
            // Pre-warm only: never download anything without the user's click.
            self.set_state(SetupPhase::Idle, "", None, None);
            return Ok(());
        }
        let target_dir = self.target_app_dir();
        let script = self.resolve_bootstrap_script().ok_or_else(|| {
            "Shiel bootstrap script was not found. Re-download Shiel Desktop or run install.sh first.".to_string()
        })?;
        self.set_state(
            SetupPhase::Bootstrapping,
            "Preparing Shiel's Python environment (no admin needed)…",
            None,
            None,
        );
        self.set_runtime(RuntimeState::Bootstrapping, "Preparing Shiel's runtime…", None);
        self.bootstrap_running.store(true, Ordering::SeqCst);
        let res = self.run_bootstrap_script(&script, &target_dir, true);
        self.bootstrap_running.store(false, Ordering::SeqCst);
        if let Err(e) = res {
            self.set_runtime(RuntimeState::Failed, "Preparing Shiel's runtime failed.", Some(e.clone()));
            return Err(e);
        }
        self.set_runtime(RuntimeState::Ready, "Shiel runtime is installed.", None);
        let plan = self
            .plan_launch()
            .ok_or_else(|| "Shiel app directory was not found after bootstrap.".to_string())?;
        let py = venv_python(&plan.app_dir)
            .or_else(system_python)
            .ok_or_else(|| "Python 3.11+ was not found after bootstrap.".to_string())?;
        self.spawn_wizard(&py, &plan)
    }

    /// Start the runtime bootstrap on a background thread if it is needed and not already running.
    fn ensure_bootstrap(self: &Arc<Self>) {
        let target = self.target_app_dir();
        if runtime_ready(&target) {
            self.set_runtime(RuntimeState::Ready, "Shiel runtime is installed.", None);
            return;
        }
        if self.bootstrap_running.swap(true, Ordering::SeqCst) {
            return;
        }
        let Some(script) = self.resolve_bootstrap_script() else {
            self.bootstrap_running.store(false, Ordering::SeqCst);
            self.set_runtime(
                RuntimeState::Failed,
                "Shiel's bootstrap script was not found.",
                Some("install.sh / install.ps1 is missing from Shiel Desktop's resources.".into()),
            );
            return;
        };
        self.set_runtime(
            RuntimeState::Bootstrapping,
            "Preparing Shiel's runtime in the background…",
            None,
        );
        let mgr = Arc::clone(self);
        std::thread::spawn(move || {
            match mgr.run_bootstrap_script(&script, &target, false) {
                Ok(()) => mgr.set_runtime(RuntimeState::Ready, "Shiel runtime is installed.", None),
                Err(e) => {
                    mgr.push_log(format!("runtime error: {e}"));
                    mgr.set_runtime(RuntimeState::Failed, "Preparing Shiel's runtime failed.", Some(e));
                }
            }
            mgr.bootstrap_running.store(false, Ordering::SeqCst);
        });
    }

    fn spawn_wizard(&self, py: &Path, plan: &WizardLaunch) -> Result<(), String> {
        let script = plan.wizard_dir.join("setup_server.py");
        if !script.is_file() {
            return Err(format!("setup_server.py not found in {}", plan.wizard_dir.display()));
        }
        self.set_state(SetupPhase::Starting, "Opening the Setup Wizard…", None, None);
        self.push_log(format!("Starting {} -I {}", py.display(), script.display()));

        let mut cmd = Command::new(py);
        cmd.arg("-I")
            .arg(&script)
            .args(["--listen", "127.0.0.1", "--port", "0", "--json-ready", "--exit-with-parent"])
            .current_dir(&plan.wizard_dir)
            .env("SHIEL_APP_DIR", &plan.app_dir)
            // The wizard exits when this pipe closes, i.e. when Shiel Desktop quits, crashes or is
            // force-killed (Drop never runs then). `Child` keeps the write end open meanwhile.
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        if let Some(ref st) = plan.static_dir {
            cmd.env("SHIEL_SETUP_STATIC_DIR", st);
        }
        if let Some(bs) = self.resolve_bootstrap_script() {
            cmd.env("SHIEL_BOOTSTRAP_SCRIPT", bs);
        }
        no_console_window(&mut cmd);

        let mut child = cmd
            .spawn()
            .map_err(|e| format!("Failed to start setup_server.py: {e}"))?;

        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| "Could not capture setup_server.py stdout.".to_string())?;
        let mut reader = BufReader::new(stdout);
        let mut line = String::new();
        reader
            .read_line(&mut line)
            .map_err(|e| format!("Failed reading setup server startup: {e}"))?;

        let parsed: serde_json::Value = match serde_json::from_str(line.trim()) {
            Ok(v) => v,
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("Setup server did not report ready ({e}): {}", line.trim()));
            }
        };
        let port = parsed
            .get("port")
            .and_then(|v| v.as_u64())
            .and_then(|p| u16::try_from(p).ok())
            .ok_or_else(|| "Setup server returned no port.".to_string())?;
        let token = parsed
            .get("token")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .ok_or_else(|| "Setup server returned no token.".to_string())?
            .to_string();

        if let Ok(mut guard) = self.active.lock() {
            if let Some(mut prev) = guard.take() {
                let _ = prev.child.kill();
                let _ = prev.child.wait();
            }
            *guard = Some(ActiveProcess { port, token, child });
        }

        self.push_log(format!("Setup wizard ready on 127.0.0.1:{port}"));
        self.set_state(SetupPhase::Ready, "Setup wizard is ready.", None, Some(port));
        Ok(())
    }

    /// Run install.sh / install.ps1 in bootstrap-only mode, streaming its output into the snapshot
    /// and into `<parent>/.<name>.bootstrap.log` (which the wizard's runtime step relays).
    /// `foreground`: "==>" lines drive the main phase message (serial fallback); otherwise they only
    /// update the runtime message so the already-open wizard is unaffected.
    fn run_bootstrap_script(&self, script: &Path, target_dir: &Path, foreground: bool) -> Result<(), String> {
        self.push_log(format!("Running bootstrap: {}", script.display()));
        let mut cmd = if cfg!(target_os = "windows") {
            let mut c = Command::new("powershell");
            c.args(["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"])
                .arg(script)
                .args(["-BootstrapOnly", "-AppDir"])
                .arg(target_dir);
            c
        } else {
            let mut c = Command::new("bash");
            c.arg(script)
                .arg("--bootstrap-only")
                .arg("--app-dir")
                .arg(target_dir);
            c
        };
        // A release build installs the server code of its own release tag (set at build time by
        // .github/workflows/release.yml), not whatever is on main; SHIEL_REPO_BRANCH still wins.
        if std::env::var_os("SHIEL_REPO_BRANCH").is_none() {
            if let Some(r) = option_env!("SHIEL_RELEASE_REF").filter(|r| !r.is_empty()) {
                cmd.env("SHIEL_REPO_BRANCH", r);
            }
        }
        cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
        no_console_window(&mut cmd);

        let (_, _, log_path) = bootstrap_lock_paths(target_dir);
        let mut log_file = log_path
            .parent()
            .and_then(|p| std::fs::create_dir_all(p).ok())
            .and_then(|_| File::create(&log_path).ok());

        let mut child = cmd
            .spawn()
            .map_err(|e| format!("Could not launch bootstrap script: {e}"))?;
        // Drain stderr on its own thread so a chatty pip can't block on a full pipe.
        let stderr_tail = Arc::new(Mutex::new(Vec::<String>::new()));
        let stderr_handle = child.stderr.take().map(|stderr| {
            let tail = Arc::clone(&stderr_tail);
            std::thread::spawn(move || {
                for line in BufReader::new(stderr).lines().map_while(Result::ok) {
                    let clean = strip_ansi(&line);
                    if clean.trim().is_empty() {
                        continue;
                    }
                    if let Ok(mut t) = tail.lock() {
                        t.push(clean);
                        if t.len() > 8 {
                            t.remove(0);
                        }
                    }
                }
            })
        });
        if let Some(stdout) = child.stdout.take() {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                let clean = strip_ansi(&line);
                if let Some(f) = log_file.as_mut() {
                    let _ = writeln!(f, "{clean}");
                    let _ = f.flush();
                }
                if let Some(msg) = clean.strip_prefix("==>") {
                    // The raw script line stays in the log; the user sees a fixed friendly step.
                    let friendly = friendly_bootstrap_step(msg);
                    if foreground {
                        self.set_state(SetupPhase::Bootstrapping, friendly, None, None);
                    } else {
                        self.set_runtime(RuntimeState::Bootstrapping, friendly, None);
                    }
                }
                self.push_log(clean);
            }
        }
        let status = child
            .wait()
            .map_err(|e| format!("Waiting for bootstrap script failed: {e}"))?;
        if let Some(h) = stderr_handle {
            let _ = h.join();
        }
        if !status.success() {
            let tail = stderr_tail.lock().map(|t| t.clone()).unwrap_or_default();
            for l in &tail {
                self.push_log(l.clone());
            }
            let code = status
                .code()
                .map(|c| format!("exit code {c}"))
                .unwrap_or_else(|| "interrupted".to_string());
            return Err(match tail.last() {
                Some(last) => format!("Bootstrap stopped ({code}): {last}"),
                None => format!("Bootstrap stopped ({code})"),
            });
        }
        Ok(())
    }
}

impl Drop for SetupManager {
    fn drop(&mut self) {
        if let Ok(mut guard) = self.active.lock() {
            if let Some(mut proc) = guard.take() {
                let _ = proc.child.kill();
                let _ = proc.child.wait();
            }
        }
    }
}

/// Maps an install script "==>" line to one of three fixed, jargon-free steps.
fn friendly_bootstrap_step(raw: &str) -> &'static str {
    let l = raw.to_ascii_lowercase();
    if l.contains("uv") && l.contains("install") {
        "Getting Shiel ready (step 2 of 3)…"
    } else if l.contains("python") || l.contains("node") || l.contains("command") || l.contains("wizard") {
        "Getting Shiel ready (step 3 of 3)…"
    } else {
        "Getting Shiel ready (step 1 of 3)…"
    }
}

/// Child processes (bootstrap script, wizard, interpreter probes) must not inherit the library
/// paths of an AppImage's bundled runtime: they would load Shiel's libraries into curl or Python.
fn strip_appimage_env(cmd: &mut Command) {
    #[cfg(target_os = "linux")]
    if std::env::var_os("APPIMAGE").is_some() {
        for k in ["LD_LIBRARY_PATH", "LD_PRELOAD", "PYTHONHOME", "PYTHONPATH"] {
            cmd.env_remove(k);
        }
    }
    #[cfg(not(target_os = "linux"))]
    let _ = cmd;
}

#[allow(unused_variables)]
pub(crate) fn no_console_window(cmd: &mut Command) {
    strip_appimage_env(cmd);
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
}

fn has_shiel_checkout(dir: &Path) -> bool {
    dir.join("setup_server.py").is_file() && dir.join("server.py").is_file()
}

fn has_wizard_files(dir: &Path) -> bool {
    WIZARD_FILES.iter().all(|f| dir.join(f).is_file())
}

/// `(lock_dir, status_file, log_file)` for an install dir — must match install.sh / install.ps1
/// (`<parent>/.<name>.bootstrap.*`) and `setup_apply.bootstrap_lock_paths()`.
pub fn bootstrap_lock_paths(app_dir: &Path) -> (PathBuf, PathBuf, PathBuf) {
    let parent = app_dir
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."));
    let name = app_dir
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| "shiel-app".into());
    let base = format!(".{name}.bootstrap");
    (
        parent.join(format!("{base}.lock")),
        parent.join(format!("{base}.status")),
        parent.join(format!("{base}.log")),
    )
}

pub(crate) fn venv_python(app_dir: &Path) -> Option<PathBuf> {
    let rels = if cfg!(target_os = "windows") {
        ["venv\\Scripts\\python.exe", ".venv\\Scripts\\python.exe"]
    } else {
        ["venv/bin/python", ".venv/bin/python"]
    };
    rels.iter().map(|r| app_dir.join(r)).find(|p| p.is_file())
}

/// Repo + venv exist, and no bootstrap is mid-flight or ended in failure.
fn runtime_ready(app_dir: &Path) -> bool {
    if !has_shiel_checkout(app_dir) || venv_python(app_dir).is_none() {
        return false;
    }
    let (lock_dir, status_file, _) = bootstrap_lock_paths(app_dir);
    if lock_dir.is_dir() {
        return false;
    }
    let status = std::fs::read_to_string(status_file).unwrap_or_default();
    let status = status.trim();
    !(status.starts_with("fail") || status.starts_with("running"))
}

/// Candidate interpreters, most specific first. GUI apps get a minimal PATH, so well-known
/// install locations are listed explicitly. macOS's /usr/bin/python3 is skipped: it is 3.9 and,
/// without the Command Line Tools, pops an install dialog.
fn python_candidates() -> Vec<PathBuf> {
    let mut out: Vec<PathBuf> = Vec::new();
    let mut dirs_list: Vec<PathBuf> = std::env::var_os("PATH")
        .map(|p| std::env::split_paths(&p).collect())
        .unwrap_or_default();
    let home = dirs::home_dir().unwrap_or_else(|| PathBuf::from("."));
    if cfg!(target_os = "windows") {
        if let Some(local) = dirs::data_local_dir() {
            for v in ["313", "312", "311"] {
                dirs_list.push(local.join("Programs").join("Python").join(format!("Python{v}")));
            }
        }
        for d in &dirs_list {
            if d.to_string_lossy().to_lowercase().contains("windowsapps") {
                continue; // Microsoft Store alias stub
            }
            for n in ["python.exe", "python3.exe"] {
                out.push(d.join(n));
            }
        }
        if let Some(roaming) = dirs::data_dir() {
            push_uv_pythons(&roaming.join("uv").join("python"), "python.exe", &mut out);
        }
    } else {
        dirs_list.push(home.join(".local").join("bin"));
        dirs_list.push(PathBuf::from("/opt/homebrew/bin"));
        dirs_list.push(PathBuf::from("/usr/local/bin"));
        dirs_list.push(PathBuf::from("/Library/Frameworks/Python.framework/Versions/Current/bin"));
        dirs_list.push(PathBuf::from("/usr/bin"));
        for d in &dirs_list {
            if cfg!(target_os = "macos") && d.starts_with("/usr/bin") {
                continue;
            }
            for n in ["python3.13", "python3.12", "python3.11", "python3"] {
                out.push(d.join(n));
            }
        }
        push_uv_pythons(
            &home.join(".local").join("share").join("uv").join("python"),
            "bin/python3",
            &mut out,
        );
    }
    let mut seen = std::collections::HashSet::new();
    out.into_iter()
        .filter(|p| p.is_file() && seen.insert(p.clone()))
        .collect()
}

fn push_uv_pythons(root: &Path, rel: &str, out: &mut Vec<PathBuf>) {
    let Ok(rd) = std::fs::read_dir(root) else {
        return;
    };
    let mut found: Vec<PathBuf> = rd
        .filter_map(Result::ok)
        .map(|e| e.path())
        .filter(|p| {
            p.file_name()
                .map(|n| n.to_string_lossy().starts_with("cpython-3."))
                .unwrap_or(false)
        })
        .map(|p| p.join(rel))
        .collect();
    found.sort();
    found.reverse();
    out.extend(found);
}

/// First Python 3.11+ found on this machine (the wizard itself is stdlib-only).
fn system_python() -> Option<PathBuf> {
    python_candidates().into_iter().find(|cand| {
        let mut cmd = Command::new(cand);
        cmd.args([
            "-I",
            "-c",
            "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)",
        ])
        .stdout(Stdio::null())
        .stderr(Stdio::null());
        no_console_window(&mut cmd);
        cmd.status().map(|s| s.success()).unwrap_or(false)
    })
}

fn strip_ansi(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut chars = s.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\x1b' && chars.peek() == Some(&'[') {
            chars.next();
            for nc in chars.by_ref() {
                if ('@'..='~').contains(&nc) {
                    break;
                }
            }
        } else {
            out.push(c);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{Duration, Instant};

    fn repo_root() -> PathBuf {
        SetupManager::dev_root().canonicalize().unwrap()
    }

    /// Lay out a fake Tauri resource dir like the bundle: wizard/ + static/ + install.sh.
    fn fake_resources(dir: &Path) {
        let root = repo_root();
        std::fs::create_dir_all(dir.join("wizard")).unwrap();
        for f in WIZARD_FILES {
            std::fs::copy(root.join(f), dir.join("wizard").join(f)).unwrap();
        }
        std::fs::create_dir_all(dir.join("static")).unwrap();
        std::fs::write(dir.join("static").join("setup.html"), "<html>wizard</html>").unwrap();
        std::fs::copy(root.join("install.sh"), dir.join("install.sh")).unwrap();
        std::fs::copy(root.join("install.ps1"), dir.join("install.ps1")).unwrap();
    }

    fn bootstrap_script_name() -> &'static str {
        if cfg!(target_os = "windows") {
            "install.ps1"
        } else {
            "install.sh"
        }
    }

    #[test]
    fn strip_ansi_removes_color_codes() {
        assert_eq!(strip_ansi("\x1b[1m==>\x1b[0m Installing uv"), "==> Installing uv");
        assert_eq!(strip_ansi("plain text"), "plain text");
    }

    #[test]
    fn setup_manager_starts_idle_and_finds_dev_repo() {
        let mgr = SetupManager::new(None);
        let snap = mgr.snapshot();
        assert_eq!(snap.phase, SetupPhase::Idle);
        assert_eq!(snap.runtime, RuntimeState::Unknown);
        assert!(!snap.ready);
        assert!(mgr.endpoint().is_none());
        // In this workspace, dev repo root has setup_server.py and install.sh
        assert!(mgr.resolve_existing_app_dir().is_some());
        assert!(mgr.resolve_bootstrap_script().is_some());
    }

    #[test]
    fn bundled_wizard_files_exist_and_are_in_tauri_resources() {
        let root = repo_root();
        for f in WIZARD_FILES {
            assert!(root.join(f).is_file(), "missing wizard file {f}");
        }
        let conf = std::fs::read_to_string(root.join("desktop/src-tauri/tauri.conf.json")).unwrap();
        for f in WIZARD_FILES {
            assert!(
                conf.contains(&format!("\"wizard/{f}\"")),
                "tauri.conf.json resources lacks wizard/{f}"
            );
        }
    }

    /// Every repo-local module imported by a bundled wizard file must itself be bundled,
    /// otherwise the wizard crashes on a fresh machine (no checkout to fall back on).
    #[test]
    fn bundled_wizard_files_are_import_closed() {
        let root = repo_root();
        for f in WIZARD_FILES.iter().filter(|f| f.ends_with(".py")) {
            let src = std::fs::read_to_string(root.join(f)).unwrap();
            for line in src.lines() {
                let t = line.trim_start();
                let module = if let Some(rest) = t.strip_prefix("import ") {
                    rest.split([' ', ',', '.']).next()
                } else if let Some(rest) = t.strip_prefix("from ") {
                    rest.split([' ', '.']).next()
                } else {
                    None
                };
                let Some(m) = module.filter(|m| !m.is_empty()) else { continue };
                let file = format!("{m}.py");
                if root.join(&file).is_file() {
                    assert!(
                        WIZARD_FILES.contains(&file.as_str()),
                        "{f} imports {m}, which is not in WIZARD_FILES / tauri.conf.json resources"
                    );
                }
            }
        }
    }

    #[test]
    fn plan_launch_falls_back_to_bundled_wizard_when_app_dir_missing() {
        let res = tempfile::tempdir().unwrap();
        fake_resources(res.path());
        let apps = tempfile::tempdir().unwrap();
        let app_dir = apps.path().join("shiel-app"); // does not exist yet (fresh machine)
        let mgr = SetupManager::with_app_dir(Some(res.path().to_path_buf()), Some(app_dir.clone()));
        let plan = mgr.plan_launch().expect("bundled wizard plan");
        assert_eq!(plan.app_dir, app_dir);
        assert_eq!(plan.wizard_dir, res.path().join("wizard"));
        assert_eq!(plan.static_dir, Some(res.path().join("static")));
        assert!(plan.needs_bootstrap);
        assert_eq!(mgr.resolve_bootstrap_script(), Some(res.path().join(bootstrap_script_name())));

        // No resources and no checkout -> nothing to run without a bootstrap first.
        let bare = SetupManager::with_app_dir(None, Some(app_dir));
        assert!(bare.plan_launch().is_none());
    }

    #[test]
    fn plan_launch_prefers_app_dir_checkout() {
        let res = tempfile::tempdir().unwrap();
        fake_resources(res.path());
        let app = tempfile::tempdir().unwrap();
        for f in WIZARD_FILES {
            std::fs::copy(repo_root().join(f), app.path().join(f)).unwrap();
        }
        std::fs::write(app.path().join("server.py"), "").unwrap();
        std::fs::create_dir_all(app.path().join("static")).unwrap();
        std::fs::write(app.path().join("static").join("setup.html"), "x").unwrap();
        let mgr = SetupManager::with_app_dir(Some(res.path().to_path_buf()), Some(app.path().to_path_buf()));
        let plan = mgr.plan_launch().unwrap();
        assert_eq!(plan.wizard_dir, app.path());
        assert_eq!(plan.static_dir, None);
        assert!(plan.needs_bootstrap);
        assert!(!runtime_ready(app.path()));
    }

    #[test]
    fn lock_paths_match_install_sh_convention() {
        let (lock, status, log) = bootstrap_lock_paths(Path::new("/home/u/.local/share/shiel-app"));
        assert_eq!(lock, PathBuf::from("/home/u/.local/share/.shiel-app.bootstrap.lock"));
        assert_eq!(status, PathBuf::from("/home/u/.local/share/.shiel-app.bootstrap.status"));
        assert_eq!(log, PathBuf::from("/home/u/.local/share/.shiel-app.bootstrap.log"));
        let sh = std::fs::read_to_string(repo_root().join("install.sh")).unwrap();
        assert!(sh.contains(r#"LOCK_BASE="$(dirname "$APP_DIR")/.$(basename "$APP_DIR").bootstrap""#));
    }

    #[test]
    #[cfg(not(target_os = "windows"))]
    fn runtime_ready_honours_status_and_lock() {
        let apps = tempfile::tempdir().unwrap();
        let app = apps.path().join("shiel-app");
        std::fs::create_dir_all(app.join("venv/bin")).unwrap();
        std::fs::write(app.join("venv/bin/python"), "").unwrap();
        std::fs::write(app.join("server.py"), "").unwrap();
        std::fs::write(app.join("setup_server.py"), "").unwrap();
        assert!(runtime_ready(&app)); // legacy install: no status file
        let (lock, status, _) = bootstrap_lock_paths(&app);
        std::fs::write(&status, "fail 1\n").unwrap();
        assert!(!runtime_ready(&app));
        std::fs::write(&status, "ok\n").unwrap();
        assert!(runtime_ready(&app));
        std::fs::create_dir_all(&lock).unwrap();
        assert!(!runtime_ready(&app));
    }

    #[test]
    fn snapshot_changes_tick_the_watch_channel() {
        let mgr = SetupManager::new(None);
        let mut rx = mgr.subscribe();
        rx.borrow_and_update();
        assert!(!rx.has_changed().unwrap());
        mgr.set_runtime(RuntimeState::Bootstrapping, "x", None);
        assert!(rx.has_changed().unwrap());
        rx.borrow_and_update();
        mgr.push_log("hello");
        assert!(rx.has_changed().unwrap());
    }

    #[test]
    fn prewarm_without_any_wizard_source_stays_idle_and_never_bootstraps() {
        let apps = tempfile::tempdir().unwrap();
        let mgr = SetupManager::with_app_dir(None, Some(apps.path().join("shiel-app")));
        mgr.prewarm();
        let t0 = Instant::now();
        while mgr.launching.load(Ordering::SeqCst) && t0.elapsed() < Duration::from_secs(10) {
            std::thread::sleep(Duration::from_millis(5));
        }
        let snap = mgr.snapshot();
        assert_eq!(snap.phase, SetupPhase::Idle);
        assert!(!mgr.bootstrap_running.load(Ordering::SeqCst));
        assert!(!apps.path().join("shiel-app").exists());
    }

    /// Measures launch -> phase=ready for a fresh machine (app dir missing, wizard from the bundled
    /// resources, system Python). Uses prewarm() so no runtime bootstrap/network is involved; the
    /// bootstrap runs on its own thread after "ready" and does not affect this number.
    /// `cargo test --lib launch_to_ready_timing -- --ignored --nocapture`
    #[test]
    #[ignore]
    fn launch_to_ready_timing() {
        let mut times = Vec::new();
        for _ in 0..7 {
            let res = tempfile::tempdir().unwrap();
            fake_resources(res.path());
            let apps = tempfile::tempdir().unwrap();
            let mgr = SetupManager::with_app_dir(
                Some(res.path().to_path_buf()),
                Some(apps.path().join("shiel-app")),
            );
            let t0 = Instant::now();
            mgr.prewarm();
            while mgr.snapshot().phase != SetupPhase::Ready {
                assert_ne!(mgr.snapshot().phase, SetupPhase::Error, "{:?}", mgr.snapshot());
                assert!(t0.elapsed() < Duration::from_secs(20));
                std::thread::sleep(Duration::from_millis(1));
            }
            times.push(t0.elapsed());
            mgr.stop();
        }
        times.sort();
        eprintln!("launch->ready: {:?} (median {:?})", times, times[times.len() / 2]);
    }
}
