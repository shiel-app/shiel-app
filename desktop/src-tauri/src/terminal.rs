//! Local PTYs exposed only through the desktop loopback gateway.
use crate::{gateway::is_authorized, state::AppState};
use axum::{
    extract::{Query, State},
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use portable_pty::{native_pty_system, Child, CommandBuilder, MasterPty, PtySize};
use rand::RngCore;
use serde::Deserialize;
use serde_json::json;
use std::{
    collections::{HashMap, VecDeque},
    io::{Read, Write},
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};
use tokio::sync::Notify;
const LIMIT: usize = 1024 * 1024;
const CHUNK: usize = 64 * 1024;
/// How long an output request waits for new bytes before returning empty.
const LONG_POLL: Duration = Duration::from_secs(25);
/// A session nobody has touched for this long lost its page (reload, crash) and is reaped. A live page
/// re-polls within a moment of each long-poll returning, so this is several poll cycles.
const STALE_AFTER: Duration = Duration::from_secs(90);
/// Most terminals open at once.
const MAX_SESSIONS: usize = 4;
#[derive(Default)]
struct Output {
    bytes: VecDeque<u8>,
    start: u64,
}
impl Output {
    fn push(&mut self, data: &[u8]) {
        self.bytes.extend(data);
        while self.bytes.len() > LIMIT {
            self.bytes.pop_front();
            self.start += 1;
        }
    }
    fn read(&self, from: u64) -> (Vec<u8>, u64, bool) {
        let end = self.start + self.bytes.len() as u64;
        let pos = from.clamp(self.start, end);
        let data = self
            .bytes
            .iter()
            .skip((pos - self.start) as usize)
            .take(CHUNK)
            .copied()
            .collect::<Vec<_>>();
        let next = pos + data.len() as u64;
        (data, next, from < self.start || from > end)
    }
}
/// Output shared by the reader thread and any waiting `output` requests.
#[derive(Default)]
struct Buffer {
    output: Mutex<Output>,
    exited: AtomicBool,
    closed: AtomicBool,
    notify: Notify,
}
impl Buffer {
    fn push(&self, data: &[u8]) -> bool {
        let Ok(mut o) = self.output.lock() else {
            return false;
        };
        o.push(data);
        drop(o);
        self.notify.notify_waiters();
        true
    }
    fn finish(&self) {
        self.exited.store(true, Ordering::Release);
        self.notify.notify_waiters();
    }
    fn close(&self) {
        self.closed.store(true, Ordering::Release);
        self.notify.notify_waiters();
    }
    /// Returns (data, next, truncated, exited). Waits up to `wait` when nothing is new past `from`;
    /// returns early on data, truncation, exit or close.
    async fn wait(&self, from: u64, wait: Duration) -> Option<(Vec<u8>, u64, bool, bool)> {
        let deadline = Instant::now() + wait;
        loop {
            let notified = self.notify.notified();
            tokio::pin!(notified);
            // Register before checking so a push between the check and the await is not missed.
            notified.as_mut().enable();
            let done = self.exited.load(Ordering::Acquire) || self.closed.load(Ordering::Acquire);
            let (data, next, truncated, finished) = {
                let o = self.output.lock().ok()?;
                let (data, next, truncated) = o.read(from);
                let finished = done && next == o.start + o.bytes.len() as u64;
                (data, next, truncated, finished)
            };
            if !data.is_empty() || truncated || finished || Instant::now() >= deadline {
                return Some((data, next, truncated, finished));
            }
            let _ = tokio::time::timeout_at(deadline.into(), notified).await;
        }
    }
}
struct Session {
    master: Mutex<Box<dyn MasterPty + Send>>,
    writer: Mutex<Box<dyn Write + Send>>,
    child: Mutex<Option<Box<dyn Child + Send + Sync>>>,
    shell_pid: Option<u32>,
    buf: Arc<Buffer>,
    /// Last request that touched this session; see `STALE_AFTER`.
    last_seen: Mutex<Instant>,
}
/// True when something other than the shell owns the terminal's foreground.
fn is_busy(foreground: Option<i64>, shell: Option<u32>) -> bool {
    matches!((foreground, shell), (Some(f), Some(s)) if f > 0 && f != s as i64)
}
impl Session {
    fn touch(&self) {
        if let Ok(mut t) = self.last_seen.lock() {
            *t = Instant::now();
        }
    }
    fn idle_for(&self) -> Duration {
        self.last_seen.lock().map(|t| t.elapsed()).unwrap_or_default()
    }
    fn stop(&self) {
        self.buf.close();
        if let Ok(mut slot) = self.child.lock() {
            if let Some(mut child) = slot.take() {
                std::thread::spawn(move || {
                    let _ = child.kill();
                    let _ = child.wait();
                });
            }
        }
    }
}
impl Drop for Session {
    fn drop(&mut self) {
        self.stop();
    }
}
#[derive(Default)]
pub struct TerminalManager {
    sessions: Mutex<HashMap<String, Arc<Session>>>,
}
/// Arguments and extra environment for the interactive shell (not Windows). The shell runs as a login
/// shell so an app opened from Finder or the Dock still gets the PATH from ~/.zprofile (Homebrew and
/// friends), and always gets a UTF-8 locale because launchd starts GUI apps without LANG.
#[cfg(not(windows))]
fn shell_launch(lang: Option<&str>, lc_all: Option<&str>, lc_ctype: Option<&str>) -> (Vec<String>, Vec<(String, String)>) {
    let utf8 = |v: Option<&str>| v.map_or(false, |v| {
        let v = v.to_ascii_uppercase();
        v.contains("UTF-8") || v.contains("UTF8")
    });
    let set = |v: Option<&str>| v.map_or(false, |v| !v.is_empty());
    let mut env = vec![
        ("TERM".to_string(), "xterm-256color".to_string()),
        ("COLORTERM".to_string(), "truecolor".to_string()),
    ];
    // The first non-empty of LC_ALL, LC_CTYPE, LANG decides the character set.
    let effective = [lc_all, lc_ctype, lang].into_iter().find(|v| set(*v)).flatten();
    if !utf8(effective) {
        // Only override the variable that is in charge; keep the user's language when they set one.
        if set(lc_all) {
            env.push(("LC_ALL".into(), "en_US.UTF-8".into()));
        } else if set(lc_ctype) {
            env.push(("LC_CTYPE".into(), "en_US.UTF-8".into()));
        } else {
            env.push(("LANG".into(), "en_US.UTF-8".into()));
        }
    }
    (vec!["-l".to_string()], env)
}

fn size(cols: u16, rows: u16) -> PtySize {
    PtySize {
        rows: rows.clamp(2, 500),
        cols: cols.clamp(2, 500),
        pixel_width: 0,
        pixel_height: 0,
    }
}
impl TerminalManager {
    fn start(&self, cwd: Option<String>, cols: u16, rows: u16) -> Result<String, String> {
        let mut sessions = self.sessions.lock().map_err(|_| "Terminal unavailable")?;
        reap_stale(&mut sessions, STALE_AFTER);
        if sessions.len() >= MAX_SESSIONS {
            return Err("Close a terminal before opening another".into());
        }
        let cwd = cwd
            .map(PathBuf::from)
            .or_else(dirs::home_dir)
            .ok_or("Home directory unavailable")?;
        if !cwd.is_absolute() || !cwd.is_dir() {
            return Err("Choose an existing local folder".into());
        }
        let pty = native_pty_system()
            .openpty(size(cols, rows))
            .map_err(|e| e.to_string())?;
        #[cfg(windows)]
        let shell = std::env::var("COMSPEC").unwrap_or_else(|_| "cmd.exe".into());
        #[cfg(not(windows))]
        let shell = std::env::var("SHELL").unwrap_or_else(|_| "/bin/sh".into());
        let mut cmd = CommandBuilder::new(shell);
        cmd.cwd(cwd);
        #[cfg(windows)]
        cmd.env("TERM", "xterm-256color");
        #[cfg(not(windows))]
        {
            let var = |k: &str| std::env::var(k).ok();
            let (args, env) = shell_launch(var("LANG").as_deref(), var("LC_ALL").as_deref(), var("LC_CTYPE").as_deref());
            cmd.args(args);
            for (k, v) in env {
                cmd.env(k, v);
            }
        }
        let mut reader = pty.master.try_clone_reader().map_err(|e| e.to_string())?;
        let writer = pty.master.take_writer().map_err(|e| e.to_string())?;
        let child = pty.slave.spawn_command(cmd).map_err(|e| e.to_string())?;
        drop(pty.slave);
        let shell_pid = child.process_id();
        let buf = Arc::new(Buffer::default());
        let out = buf.clone();
        std::thread::spawn(move || {
            let mut buf = [0u8; 8192];
            loop {
                match reader.read(&mut buf) {
                    Ok(0) | Err(_) => break,
                    Ok(n) => {
                        if !out.push(&buf[..n]) {
                            break;
                        }
                    }
                }
            }
            out.finish();
        });
        let mut random = [0u8; 24];
        rand::thread_rng().fill_bytes(&mut random);
        let id = hex::encode(random);
        sessions.insert(
            id.clone(),
            Arc::new(Session {
                master: Mutex::new(pty.master),
                writer: Mutex::new(writer),
                child: Mutex::new(Some(child)),
                shell_pid,
                buf,
                last_seen: Mutex::new(Instant::now()),
            }),
        );
        Ok(id)
    }
    fn get(&self, id: &str) -> Option<Arc<Session>> {
        let session = self.sessions.lock().ok()?.get(id).cloned()?;
        session.touch();
        Some(session)
    }
    fn close(&self, id: &str) -> bool {
        let session = self.sessions.lock().ok().and_then(|mut s| s.remove(id));
        if let Some(session) = session {
            session.stop();
            true
        } else {
            false
        }
    }
}
/// Stops and removes every session untouched for `max_age`: its page is gone, so nobody can close it.
fn reap_stale(sessions: &mut HashMap<String, Arc<Session>>, max_age: Duration) {
    let stale: Vec<String> = sessions
        .iter()
        .filter(|(_, s)| s.idle_for() >= max_age)
        .map(|(id, _)| id.clone())
        .collect();
    for id in stale {
        if let Some(s) = sessions.remove(&id) {
            s.stop();
        }
    }
}

// A non-simple header prevents cross-origin browser requests; POSTs additionally validate Origin.
fn authorized(s: &AppState, h: &HeaderMap) -> bool {
    if !is_authorized(s, h) || h.get("x-shiel-terminal").and_then(|v| v.to_str().ok()) != Some("1")
    {
        return false;
    }
    let Some(host) = h.get(header::HOST).and_then(|v| v.to_str().ok()) else {
        return false;
    };
    let Some(port) = host
        .strip_prefix("127.0.0.1:")
        .and_then(|p| p.parse::<u16>().ok())
    else {
        return false;
    };
    if port == 0 {
        return false;
    }
    if let Some(o) = h.get(header::ORIGIN) {
        return o.to_str().ok() == Some(format!("http://{host}").as_str());
    }
    true
}
fn err(status: StatusCode, e: &str) -> Response {
    (status, Json(json!({"error":e}))).into_response()
}
#[derive(Deserialize)]
struct Start {
    cwd: Option<String>,
    cols: u16,
    rows: u16,
}
#[derive(Deserialize)]
struct Id {
    id: String,
}
#[derive(Deserialize)]
struct Input {
    id: String,
    data: Vec<u8>,
}
#[derive(Deserialize)]
struct Resize {
    id: String,
    cols: u16,
    rows: u16,
}
#[derive(Deserialize)]
struct Poll {
    id: String,
    from: u64,
}
async fn start(State(s): State<Arc<AppState>>, h: HeaderMap, Json(b): Json<Start>) -> Response {
    if !authorized(&s, &h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    match s.terminal.start(b.cwd, b.cols, b.rows) {
        Ok(id) => Json(json!({"id":id})).into_response(),
        Err(e) => err(StatusCode::BAD_REQUEST, &e),
    }
}
async fn input(State(s): State<Arc<AppState>>, h: HeaderMap, Json(b): Json<Input>) -> Response {
    if !authorized(&s, &h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    if b.data.len() > CHUNK {
        return StatusCode::PAYLOAD_TOO_LARGE.into_response();
    }
    let Some(t) = s.terminal.get(&b.id) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let r = tokio::task::spawn_blocking(move || {
        t.writer
            .lock()
            .map_err(|_| "Terminal unavailable".to_string())
            .and_then(|mut w| w.write_all(&b.data).map_err(|e| e.to_string()))
    })
    .await
    .unwrap_or_else(|_| Err("Terminal unavailable".into()));
    match r {
        Ok(()) => Json(json!({"ok":true})).into_response(),
        Err(e) => err(StatusCode::BAD_REQUEST, &e),
    }
}
async fn resize(State(s): State<Arc<AppState>>, h: HeaderMap, Json(b): Json<Resize>) -> Response {
    if !authorized(&s, &h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let Some(t) = s.terminal.get(&b.id) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let r = t
        .master
        .lock()
        .map_err(|_| "Terminal unavailable".to_string())
        .and_then(|p| p.resize(size(b.cols, b.rows)).map_err(|e| e.to_string()));
    match r {
        Ok(()) => Json(json!({"ok":true})).into_response(),
        Err(e) => err(StatusCode::BAD_REQUEST, &e),
    }
}
async fn output(State(s): State<Arc<AppState>>, h: HeaderMap, Query(q): Query<Poll>) -> Response {
    if !authorized(&s, &h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let Some(t) = s.terminal.get(&q.id) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let Some((data, next, truncated, finished)) = t.buf.wait(q.from, LONG_POLL).await else {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    };
    t.touch();
    if finished {
        s.terminal.close(&q.id);
    }
    Json(json!({"data":data,"next":next,"exited":finished,"truncated":truncated})).into_response()
}
/// Whether a program other than the shell is in the terminal's foreground, and its name if known.
async fn busy(State(s): State<Arc<AppState>>, h: HeaderMap, Query(q): Query<Id>) -> Response {
    if !authorized(&s, &h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let Some(t) = s.terminal.get(&q.id) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let r = tokio::task::spawn_blocking(move || foreground(&t))
        .await
        .unwrap_or(None);
    match r {
        Some(name) => Json(json!({"busy":true,"name":name})).into_response(),
        None => Json(json!({"busy":false})).into_response(),
    }
}
#[cfg(unix)]
fn foreground(t: &Session) -> Option<String> {
    let fg = t.master.lock().ok()?.process_group_leader().map(i64::from);
    if !is_busy(fg, t.shell_pid) {
        return None;
    }
    let name = std::process::Command::new("ps")
        .args(["-o", "comm=", "-p", &fg?.to_string()])
        .output()
        .ok()
        .and_then(|o| String::from_utf8(o.stdout).ok())
        .map(|n| n.trim().rsplit('/').next().unwrap_or("").to_string())
        .unwrap_or_default();
    Some(name)
}
#[cfg(not(unix))]
fn foreground(_t: &Session) -> Option<String> {
    None
}
async fn close(State(s): State<Arc<AppState>>, h: HeaderMap, Json(b): Json<Id>) -> Response {
    if !authorized(&s, &h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    if s.terminal.close(&b.id) {
        Json(json!({"ok":true})).into_response()
    } else {
        StatusCode::NOT_FOUND.into_response()
    }
}
pub fn routes() -> Router<Arc<AppState>> {
    Router::new()
        .route("/_desktop/terminal/start", post(start))
        .route("/_desktop/terminal/input", post(input))
        .route("/_desktop/terminal/resize", post(resize))
        .route("/_desktop/terminal/output", get(output))
        .route("/_desktop/terminal/busy", get(busy))
        .route("/_desktop/terminal/close", post(close))
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn output_offsets() {
        let mut o = Output::default();
        o.push(&vec![b'x'; LIMIT + 7]);
        let (b, n, t) = o.read(0);
        assert_eq!(b.len(), CHUNK);
        assert_eq!(n, 7 + CHUNK as u64);
        assert!(t);
    }
    #[tokio::test]
    async fn wait_wakes_on_data_before_timeout() {
        let b = Arc::new(Buffer::default());
        let w = b.clone();
        let start = Instant::now();
        let h = tokio::spawn(async move { w.wait(0, Duration::from_secs(10)).await });
        tokio::time::sleep(Duration::from_millis(100)).await;
        assert!(b.push(b"hi"));
        let (data, next, truncated, exited) = h.await.unwrap().unwrap();
        assert_eq!(data, b"hi");
        assert_eq!(next, 2);
        assert!(!truncated && !exited);
        assert!(start.elapsed() < Duration::from_secs(5));
    }
    #[tokio::test]
    async fn wait_returns_existing_data_immediately() {
        let b = Buffer::default();
        b.push(b"abc");
        let (data, next, ..) = b.wait(1, Duration::from_secs(10)).await.unwrap();
        assert_eq!((data, next), (b"bc".to_vec(), 3));
    }
    #[tokio::test]
    async fn wait_times_out_empty() {
        let b = Buffer::default();
        let start = Instant::now();
        let (data, next, truncated, exited) = b.wait(0, Duration::from_millis(150)).await.unwrap();
        assert!(data.is_empty() && !truncated && !exited);
        assert_eq!(next, 0);
        assert!(start.elapsed() >= Duration::from_millis(140));
    }
    #[tokio::test]
    async fn wait_ends_on_exit_and_close() {
        let b = Arc::new(Buffer::default());
        for finish in [true, false] {
            let w = b.clone();
            let h = tokio::spawn(async move { w.wait(0, Duration::from_secs(10)).await });
            tokio::time::sleep(Duration::from_millis(50)).await;
            if finish { b.finish() } else { b.close() }
            let r = tokio::time::timeout(Duration::from_secs(2), h).await.unwrap().unwrap().unwrap();
            assert!(r.3, "exit/close must end the wait");
        }
    }
    #[cfg(not(windows))]
    #[test]
    fn shell_is_a_login_shell_with_utf8_locale() {
        let (args, env) = shell_launch(None, None, None);
        assert_eq!(args, vec!["-l"]);
        let get = |k: &str| env.iter().find(|(n, _)| n == k).map(|(_, v)| v.as_str());
        assert_eq!(get("LANG"), Some("en_US.UTF-8"));
        assert_eq!(get("TERM"), Some("xterm-256color"));
        assert_eq!(get("COLORTERM"), Some("truecolor"));
        assert_eq!(shell_launch(Some("C"), None, None).1.iter().find(|(n, _)| n == "LANG").unwrap().1, "en_US.UTF-8");
        // a UTF-8 locale the user already has is left alone
        assert!(!shell_launch(Some("zh_CN.UTF-8"), None, None).1.iter().any(|(n, _)| n == "LANG"));
        // LC_ALL wins over LANG, so a non-UTF-8 LC_ALL is what gets replaced
        let env = shell_launch(Some("en_US.UTF-8"), Some("C"), None).1;
        assert!(env.iter().any(|(n, v)| n == "LC_ALL" && v == "en_US.UTF-8"));
    }

    #[cfg(unix)]
    #[test]
    fn stale_sessions_are_reaped_so_the_cap_frees_up() {
        let dir = tempfile::tempdir().unwrap();
        let cwd = || Some(dir.path().to_string_lossy().into_owned());
        let m = TerminalManager::default();
        let ids: Vec<String> = (0..MAX_SESSIONS).map(|_| m.start(cwd(), 80, 24).unwrap()).collect();
        // all fresh: the cap holds
        assert!(m.start(cwd(), 80, 24).is_err());
        // three go quiet, one is still polled
        for id in &ids[1..] {
            *m.get(id).unwrap().last_seen.lock().unwrap() = Instant::now() - STALE_AFTER - Duration::from_secs(1);
        }
        m.get(&ids[0]).unwrap().touch();
        let fresh = m.start(cwd(), 80, 24).unwrap();
        assert!(m.get(&ids[0]).is_some(), "a polled session must survive");
        assert!(m.get(&ids[1]).is_none() && m.get(&ids[3]).is_none());
        assert!(m.get(&fresh).is_some());
        for id in std::iter::once(&ids[0]).chain(std::iter::once(&fresh)) {
            m.close(id);
        }
    }

    #[test]
    fn busy_means_foreground_is_not_the_shell() {
        assert!(!is_busy(Some(100), Some(100)));
        assert!(is_busy(Some(200), Some(100)));
        assert!(!is_busy(None, Some(100)));
        assert!(!is_busy(Some(200), None));
    }
    #[cfg(unix)]
    #[test]
    fn foreground_detects_running_program() {
        let dir = tempfile::tempdir().unwrap();
        let m = TerminalManager::default();
        let id = m
            .start(Some(dir.path().to_string_lossy().into_owned()), 80, 24)
            .unwrap();
        let t = m.get(&id).unwrap();
        // rc files may run children briefly at startup: wait for the prompt to be idle
        let idle = Instant::now() + Duration::from_secs(5);
        while Instant::now() < idle && foreground(&t).is_some() {
            std::thread::sleep(Duration::from_millis(50));
        }
        assert_eq!(foreground(&t), None);
        t.writer.lock().unwrap().write_all(b"sleep 30\n").unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        let mut name = None;
        while Instant::now() < deadline && name.as_deref() != Some("sleep") {
            std::thread::sleep(Duration::from_millis(50));
            name = foreground(&t);
        }
        assert_eq!(name.as_deref(), Some("sleep"));
        drop(t);
        assert!(m.close(&id));
    }
    #[test]
    fn terminal_requires_cookie_header_and_same_origin() {
        let dir = tempfile::tempdir().unwrap();
        let s = AppState::new(dir.path().into(), dir.path().into()).unwrap();
        let mut h = HeaderMap::new();
        h.insert(header::HOST, "127.0.0.1:18490".parse().unwrap());
        h.insert(
            header::COOKIE,
            format!("shiel_desktop={}", s.auth_token).parse().unwrap(),
        );
        assert!(!authorized(&s, &h));
        h.insert("x-shiel-terminal", "1".parse().unwrap());
        assert!(authorized(&s, &h));
        h.insert(header::ORIGIN, "http://127.0.0.1:18491".parse().unwrap());
        assert!(!authorized(&s, &h));
        h.insert(header::ORIGIN, "https://attacker.example".parse().unwrap());
        assert!(!authorized(&s, &h));
        h.insert(header::ORIGIN, "http://127.0.0.1:18490".parse().unwrap());
        assert!(authorized(&s, &h));
        h.remove(header::COOKIE);
        assert!(!authorized(&s, &h));
    }
    #[test]
    fn local_shell() {
        let dir = tempfile::tempdir().unwrap();
        let m = TerminalManager::default();
        let id = m
            .start(Some(dir.path().to_string_lossy().into_owned()), 80, 24)
            .unwrap();
        let t = m.get(&id).unwrap();
        #[cfg(unix)]
        let command = b"pwd\nprintf 'SHIEL_%s_TEST\\n' PTY\n".as_slice();
        #[cfg(windows)]
        let command = b"cd\r\nset SHIEL_PART=PTY\r\necho SHIEL_%SHIEL_PART%_TEST\r\n".as_slice();
        t.writer.lock().unwrap().write_all(command).unwrap();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        while std::time::Instant::now() < deadline
            && !String::from_utf8_lossy(&t.buf.output.lock().unwrap().read(0).0)
                .contains("SHIEL_PTY_TEST")
        {
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        assert!(
            String::from_utf8_lossy(&t.buf.output.lock().unwrap().read(0).0).contains("SHIEL_PTY_TEST")
        );
        let contents = t.buf.output.lock().unwrap().read(0).0;
        let text = String::from_utf8_lossy(&contents);
        let cwd = dir
            .path()
            .canonicalize()
            .unwrap()
            .to_string_lossy()
            .to_string();
        #[cfg(windows)]
        let cwd = cwd.strip_prefix(r"\\?\").unwrap_or(&cwd).to_string();
        assert!(
            text.contains(&cwd),
            "terminal output did not contain cwd: {text:?}"
        );
        drop(t);
        assert!(m.close(&id));
    }
}
