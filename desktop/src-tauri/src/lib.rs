pub mod config;
pub mod db;
pub mod gateway;
pub mod local_code;
pub mod model_credentials;
pub mod server_update;
pub mod setup;
pub mod state;
pub mod sync;
pub mod terminal;
pub mod traffic_lights;
pub mod updater;

use crate::state::AppState;
use crate::sync::{probe_server, ProbeOutcome};
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use tauri::ipc::CapabilityBuilder;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
#[cfg(target_os = "macos")]
use tauri::menu::{AboutMetadata, Submenu};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};

fn resolve_static_dir(app: &AppHandle) -> PathBuf {
    if let Ok(res_dir) = app.path().resource_dir() {
        let bundled = res_dir.join("static");
        if bundled.join("index.html").is_file() {
            return bundled;
        }
    }
    // Development fallback: repo root static/
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let dev_static = manifest_dir.join("..").join("..").join("static");
    if dev_static.join("index.html").is_file() {
        return dev_static;
    }
    PathBuf::from("static")
}

/// Not connected to any Shiel server yet (first run): the Welcome screen's main action is
/// "Set up this computer". Start the stdlib-only wizard server in the background now so that click
/// lands on a ready wizard. Cheap and idle-safe: one Python process listening on loopback, no
/// downloads (the runtime bootstrap only starts on the user's click), and nothing when the app is
/// already configured. Opt out with SHIEL_DESKTOP_NO_PREWARM=1.
pub fn should_prewarm_setup(cfg: &crate::config::DesktopConfig) -> bool {
    cfg.server_url.trim().is_empty()
        && std::env::var("SHIEL_DESKTOP_NO_PREWARM")
            .map(|v| v.trim().is_empty() || v == "0")
            .unwrap_or(true)
}

fn maybe_prewarm_setup(state: Arc<AppState>) {
    if !should_prewarm_setup(&state.current_config()) {
        return;
    }
    tauri::async_runtime::spawn(async move {
        // Let the first window paint before spawning Python.
        tokio::time::sleep(Duration::from_millis(400)).await;
        if should_prewarm_setup(&state.current_config()) {
            state.setup.prewarm();
        }
    });
}

/// Grants the loopback gateway origin on the `main` window only the minimal Tauri window IPC
/// needed by Tauri's built-in `data-tauri-drag-region` handler (window dragging + titlebar
/// double-click maximize/restore). Scoped dynamically to the exact bound loopback port because
/// `gateway::start_server` may fall back to an ephemeral port.
pub fn gateway_drag_capability(port: u16) -> CapabilityBuilder {
    CapabilityBuilder::new("gateway-drag")
        .window("main")
        .local(false)
        .remote(format!("http://127.0.0.1:{port}/*"))
        .permission("core:window:allow-start-dragging")
        .permission("core:window:allow-internal-toggle-maximize")
}

// JS the shell evaluates in the main window. The page's `ShielActions` contract may be missing when
// the window shows an older server's UI, so every snippet falls back or does nothing.
const JS_NEW_PRIMARY: &str = "(window.ShielActions?.newPrimary ? window.ShielActions.newPrimary() : document.getElementById('newChatTop')?.click())";
const JS_OPEN_PALETTE: &str = "(window.ShielActions?.openPalette ? window.ShielActions.openPalette() : window.ShielDesktop?.openSearch?.())";

/// Zoom limits and step for the View menu (WKWebView page zoom).
const ZOOM_MIN: f64 = 0.5;
const ZOOM_MAX: f64 = 2.0;
const ZOOM_STEP: f64 = 0.1;

/// The next zoom level for a View menu action (`delta` 0 resets to 100%), clamped and rounded so
/// repeated steps never drift (0.1 steps in floating point).
pub fn next_zoom(current: f64, delta: i32) -> f64 {
    if delta == 0 {
        return 1.0;
    }
    let next = current + ZOOM_STEP * f64::from(delta);
    ((next.clamp(ZOOM_MIN, ZOOM_MAX)) * 100.0).round() / 100.0
}

/// What an application menu item does when picked.
#[derive(Debug, PartialEq)]
pub enum MenuAction {
    /// Evaluate this script in the main window (after showing and focusing it).
    Js(&'static str),
    /// Change the main window's zoom by this many steps (0 = reset).
    Zoom(i32),
    Quit,
}

pub fn menu_action(id: &str) -> Option<MenuAction> {
    Some(match id {
        "app_new_chat" => MenuAction::Js(JS_NEW_PRIMARY),
        "app_settings" => MenuAction::Js("window.ShielActions?.openSettings?.()"),
        "app_palette" => MenuAction::Js(JS_OPEN_PALETTE),
        "app_find" => MenuAction::Js("window.FindBar?.open?.()"),
        "app_sidebar" => MenuAction::Js("window.ShielActions?.toggleSidebar?.()"),
        "app_side_panel" => MenuAction::Js("window.ShielActions?.toggleSidePanel?.()"),
        "app_zoom_in" => MenuAction::Zoom(1),
        "app_zoom_out" => MenuAction::Zoom(-1),
        "app_zoom_reset" => MenuAction::Zoom(0),
        "app_quit" => MenuAction::Quit,
        _ => return None,
    })
}

static MAIN_ZOOM: std::sync::Mutex<f64> = std::sync::Mutex::new(1.0);

/// macOS: keep the window buttons and the page's title strip in step. Places the lights for the current
/// zoom and tells the page the zoom and whether it is in full screen (it can't find out on its own).
/// Called on zoom changes, resizes (entering or leaving full screen resizes), focus and page loads; it
/// must run on the main thread.
#[cfg(target_os = "macos")]
fn push_shell_state(win: &tauri::WebviewWindow) {
    let zoom = *MAIN_ZOOM.lock().unwrap_or_else(|e| e.into_inner());
    let lights_end = traffic_lights::apply(zoom);
    if let Ok(full) = win.is_fullscreen() {
        let _ = win.eval(traffic_lights::shell_state_js(zoom, full, lights_end));
    }
}

fn handle_app_menu_event(app: &AppHandle, state: &Arc<AppState>, id: &str) {
    let Some(action) = menu_action(id) else { return };
    match action {
        MenuAction::Js(js) => {
            focus_main_window(app);
            if let Some(win) = app.get_webview_window("main") {
                let _ = win.eval(js);
            }
        }
        MenuAction::Zoom(delta) => {
            if let Some(win) = app.get_webview_window("main") {
                let mut zoom = MAIN_ZOOM.lock().unwrap_or_else(|e| e.into_inner());
                let next = next_zoom(*zoom, delta);
                if win.set_zoom(next).is_ok() {
                    *zoom = next;
                    drop(zoom);
                    #[cfg(target_os = "macos")]
                    push_shell_state(&win);
                }
            }
        }
        MenuAction::Quit => {
            state.setup.stop();
            app.exit(0);
        }
    }
}

/// macOS application menu. Tauri's default menu is replaced, so Edit keeps the predefined
/// Undo/Redo/Cut/Copy/Paste/Select All items (without them Cmd+C/V stop working in the webview).
///
/// Items for actions the page binds itself (command palette Cmd+K, sidebar Cmd+B, side panel
/// Cmd+., new chat Cmd+N, settings Cmd+, and find Cmd+F) deliberately have NO accelerator: an
/// NSMenu key equivalent is matched before the key reaches WKWebView, so the page would never see
/// that keydown and its own guards (for example not opening the palette over a dialog) would be
/// bypassed. They work by click only; the page's shortcuts keep working untouched.
#[cfg(target_os = "macos")]
fn build_app_menu(app: &AppHandle) -> tauri::Result<Menu<tauri::Wry>> {
    let about = AboutMetadata {
        name: Some("Shiel".into()),
        version: Some(app.package_info().version.to_string()),
        ..Default::default()
    };
    let settings = MenuItem::with_id(app, "app_settings", "Settings…", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "app_quit", "Quit Shiel", true, Some("CmdOrCtrl+Q"))?;
    let app_menu = Submenu::with_items(
        app,
        "Shiel",
        true,
        &[
            &PredefinedMenuItem::about(app, Some("About Shiel"), Some(about))?,
            &PredefinedMenuItem::separator(app)?,
            &settings,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::services(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::hide(app, None)?,
            &PredefinedMenuItem::hide_others(app, None)?,
            &PredefinedMenuItem::show_all(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &quit,
        ],
    )?;

    let new_chat = MenuItem::with_id(app, "app_new_chat", "New Chat", true, None::<&str>)?;
    let file_menu = Submenu::with_items(
        app,
        "File",
        true,
        &[
            &new_chat,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::close_window(app, None)?,
        ],
    )?;

    let edit_menu = Submenu::with_items(
        app,
        "Edit",
        true,
        &[
            &PredefinedMenuItem::undo(app, None)?,
            &PredefinedMenuItem::redo(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::cut(app, None)?,
            &PredefinedMenuItem::copy(app, None)?,
            &PredefinedMenuItem::paste(app, None)?,
            &PredefinedMenuItem::select_all(app, None)?,
        ],
    )?;

    let palette = MenuItem::with_id(app, "app_palette", "Command Palette", true, None::<&str>)?;
    let find = MenuItem::with_id(app, "app_find", "Find in Conversation", true, None::<&str>)?;
    let sidebar = MenuItem::with_id(app, "app_sidebar", "Toggle Sidebar", true, None::<&str>)?;
    let side_panel = MenuItem::with_id(app, "app_side_panel", "Toggle Side Panel", true, None::<&str>)?;
    let zoom_in = MenuItem::with_id(app, "app_zoom_in", "Zoom In", true, Some("CmdOrCtrl+="))?;
    let zoom_out = MenuItem::with_id(app, "app_zoom_out", "Zoom Out", true, Some("CmdOrCtrl+-"))?;
    let zoom_reset = MenuItem::with_id(app, "app_zoom_reset", "Actual Size", true, Some("CmdOrCtrl+0"))?;
    let view_menu = Submenu::with_items(
        app,
        "View",
        true,
        &[
            &palette,
            &find,
            &PredefinedMenuItem::separator(app)?,
            &sidebar,
            &side_panel,
            &PredefinedMenuItem::separator(app)?,
            &zoom_in,
            &zoom_out,
            &zoom_reset,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::fullscreen(app, None)?,
        ],
    )?;

    let window_menu = Submenu::with_items(
        app,
        "Window",
        true,
        &[
            &PredefinedMenuItem::minimize(app, None)?,
            &PredefinedMenuItem::maximize(app, Some("Zoom"))?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::bring_all_to_front(app, None)?,
        ],
    )?;

    Menu::with_items(app, &[&app_menu, &file_menu, &edit_menu, &view_menu, &window_menu])
}

fn focus_main_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
}

fn toggle_main_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let visible = win.is_visible().unwrap_or(false);
        let focused = win.is_focused().unwrap_or(false);
        if visible && focused {
            let _ = win.hide();
        } else {
            let _ = win.unminimize();
            let _ = win.show();
            let _ = win.set_focus();
        }
    }
}

/// Delay before the `tick`-th cookie check of the sign-in window: 800 ms for the first minute,
/// then 2 s. The poller runs until the window closes, so there is no end to the schedule.
pub(crate) fn auth_poll_delay(tick: u32) -> Duration {
    if tick < 75 {
        Duration::from_millis(800)
    } else {
        Duration::from_secs(2)
    }
}

/// Opens a native WebviewWindow to complete Cloudflare Access (or remote SSO) login,
/// extracts the resulting HttpOnly cookies via Tauri's WKHTTPCookieStore / WebKitGTK bridge,
/// persists them to DesktopConfig, and triggers an immediate background sync.
pub fn open_auth_window(state: Arc<AppState>, server_url: &str) -> Result<(), String> {
    let app = state
        .app_handle()
        .ok_or_else(|| "Desktop shell not ready.".to_string())?;
    let parsed = url::Url::parse(server_url).map_err(|e| format!("invalid server URL: {e}"))?;

    if let Some(existing) = app.get_webview_window("auth") {
        let _ = existing.show();
        let _ = existing.set_focus();
        return Ok(());
    }

    let auth_win = WebviewWindowBuilder::new(&app, "auth", WebviewUrl::External(parsed.clone()))
        .title("Sign in to Shiel")
        .inner_size(520.0, 680.0)
        .center()
        .resizable(true)
        .build()
        .map_err(|e| format!("open sign-in window: {e}"))?;

    let app_clone = app.clone();
    let target_url = parsed.clone();
    let server_origin = parsed.origin().ascii_serialization();
    tauri::async_runtime::spawn(async move {
        let mut tick = 0u32;
        let mut last_header: Option<String> = None;
        // Poll for as long as the sign-in window is open: a slow code from a phone or an
        // email can take far longer than a fixed deadline.
        loop {
            tokio::time::sleep(auth_poll_delay(tick)).await;
            tick = tick.saturating_add(1);
            let win = app_clone.get_webview_window("auth");
            let closed = win.is_none();
            if let Some(w) = &win {
                if let Ok(cookies) = w.cookies_for_url(target_url.clone()) {
                    if !cookies.is_empty() {
                        last_header = Some(
                            cookies
                                .iter()
                                .map(|c| format!("{}={}", c.name(), c.value()))
                                .collect::<Vec<_>>()
                                .join("; "),
                        );
                    }
                }
            }
            // The cookies may only authenticate once the window is gone, so try once more then.
            let Some(cookie_header) = last_header.clone() else {
                if closed {
                    break;
                }
                continue;
            };

            // Verify whether these cookies now authenticate /api/config
            if let ProbeOutcome::Online {
                config,
                email,
                model_name,
            } = probe_server(&state.http, &server_origin, Some(&cookie_header)).await
            {
                let _ = state.update_config(|c| {
                    c.server_url = server_origin.clone();
                    c.account_email = email.clone();
                    c.cookie_header = Some(cookie_header.clone());
                });
                state.current_db().set_kv("config", &config);
                if let Ok(mut rt) = state.runtime.write() {
                    rt.connected = true;
                    rt.auth_required = false;
                    rt.last_error = None;
                    rt.model_name = model_name;
                }
                state.trigger_sync();
                if let Some(w) = &win {
                    let _ = w.close();
                }
                if let Some(main_win) = app_clone.get_webview_window("main") {
                    let _ = main_win.eval("window.ShielDesktop?.onSignedIn?.()");
                    let _ = main_win.set_focus();
                }
                break;
            }
            if closed {
                break;
            }
        }
        let _ = auth_win;
    });

    Ok(())
}

/// Show or hide the tray's "Sync Now" row (it sits after Search History).
fn tray_sync_item(menu: &Menu<tauri::Wry>, item: &MenuItem<tauri::Wry>, local: bool) {
    let shown = menu.get("sync").is_some();
    if local && shown {
        let _ = menu.remove(item);
    } else if !local && !shown {
        let _ = menu.insert(item, 3);
    }
}

fn setup_tray(app: &AppHandle, state: Arc<AppState>) -> tauri::Result<()> {
    let show = MenuItem::with_id(app, "show", "Open Shiel", true, None::<&str>)?;
    let new_chat = MenuItem::with_id(app, "new_chat", "New Chat", true, Some("CmdOrCtrl+N"))?;
    let search = MenuItem::with_id(app, "search", "Search History", true, Some("CmdOrCtrl+K"))?;
    let sync_now = MenuItem::with_id(app, "sync", "Sync Now", true, None::<&str>)?;
    let setup_wizard = MenuItem::with_id(app, "setup", "Setup Wizard…", true, None::<&str>)?;
    let sep = PredefinedMenuItem::separator(app)?;
    let quit = MenuItem::with_id(app, "quit", "Quit Shiel", true, Some("CmdOrCtrl+Q"))?;

    let menu = Menu::with_items(app, &[&show, &new_chat, &search, &sync_now, &setup_wizard, &sep, &quit])?;
    // "Sync Now" means nothing when the server is on this computer: hide it, and follow a server switch
    tray_sync_item(&menu, &sync_now, state.current_config().server_is_local());
    {
        let (menu, sync_now, state) = (menu.clone(), sync_now.clone(), state.clone());
        tauri::async_runtime::spawn(async move {
            loop {
                tokio::time::sleep(std::time::Duration::from_secs(3)).await;
                tray_sync_item(&menu, &sync_now, state.current_config().server_is_local());
            }
        });
    }

    let mut builder = TrayIconBuilder::with_id("shiel-tray")
        .menu(&menu)
        .tooltip("Shiel — Private AI Workspace")
        .show_menu_on_left_click(false)
        .on_menu_event(move |app, event| match event.id().as_ref() {
            "show" => focus_main_window(app),
            "new_chat" => {
                focus_main_window(app);
                if let Some(win) = app.get_webview_window("main") {
                    let _ = win.eval(JS_NEW_PRIMARY);
                }
            }
            "search" => {
                focus_main_window(app);
                if let Some(win) = app.get_webview_window("main") {
                    let _ = win.eval(JS_OPEN_PALETTE);
                }
            }
            "sync" => {
                state.trigger_sync();
            }
            "setup" => {
                focus_main_window(app);
                if let Some(win) = app.get_webview_window("main") {
                    let _ = win.eval("window.ShielDesktop?.openSetup?.()");
                }
            }
            "quit" => {
                state.setup.stop();
                app.exit(0);
            }
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                focus_main_window(tray.app_handle());
            }
        });

    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    let _ = builder.build(app)?;
    Ok(())
}

/// WebKitGTK environment workarounds for machines where its default renderer shows a blank or
/// white window: NVIDIA's proprietary driver and virtual machines without 3D (a missing render
/// node means software GL). Returns the variables to set, skipping any the user already set and
/// everything when `SHIEL_WEBKIT_NO_WORKAROUNDS` is set. DMA-BUF is always off (small cost);
/// accelerated compositing only when there is no GPU render node, since that is slow with a GPU.
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
pub fn webkit_env_workarounds(
    has_render_node: bool,
    is_set: impl Fn(&str) -> bool,
) -> Vec<(&'static str, &'static str)> {
    if is_set("SHIEL_WEBKIT_NO_WORKAROUNDS") {
        return Vec::new();
    }
    let mut out = Vec::new();
    if !is_set("WEBKIT_DISABLE_DMABUF_RENDERER") {
        out.push(("WEBKIT_DISABLE_DMABUF_RENDERER", "1"));
    }
    if !has_render_node && !is_set("WEBKIT_DISABLE_COMPOSITING_MODE") {
        out.push(("WEBKIT_DISABLE_COMPOSITING_MODE", "1"));
    }
    out
}

/// Must run before the first webview is created (WebKitGTK reads these at process start-up).
#[cfg(target_os = "linux")]
fn apply_linux_webkit_workarounds() {
    let has_render_node = std::fs::read_dir("/dev/dri")
        .map(|rd| {
            rd.filter_map(Result::ok)
                .any(|e| e.file_name().to_string_lossy().starts_with("renderD"))
        })
        .unwrap_or(false);
    for (k, v) in webkit_env_workarounds(has_render_node, |k| std::env::var_os(k).is_some()) {
        std::env::set_var(k, v);
    }
}

fn app_context() -> tauri::Context {
    tauri::generate_context!()
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let _ = tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::from_default_env())
        .try_init();

    #[cfg(target_os = "linux")]
    apply_linux_webkit_workarounds();

    // Single-instance must be registered first. A second launch focuses the running window instead
    // of opening another process that would fight over mirror.db and desktop.json.
    let builder = tauri::Builder::default();
    #[cfg(any(target_os = "macos", windows, target_os = "linux"))]
    let builder = builder.plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
        focus_main_window(app);
    }));
    // Restore size, position, maximized and fullscreen. VISIBLE is left out so the window stays
    // hidden until the gateway is up (it is created `visible: false` and shown below), and
    // DECORATIONS so the overlay title bar can't be saved away. The plugin only restores a
    // position that lies on a connected monitor, and with no saved file the tauri.conf.json
    // default (1240x840, centered) stays. The sign-in window is not tracked.
    let builder = builder.plugin(
        tauri_plugin_window_state::Builder::new()
            .with_state_flags(
                tauri_plugin_window_state::StateFlags::SIZE
                    | tauri_plugin_window_state::StateFlags::POSITION
                    | tauri_plugin_window_state::StateFlags::MAXIMIZED
                    | tauri_plugin_window_state::StateFlags::FULLSCREEN,
            )
            .with_denylist(&["auth"])
            .build(),
    );
    #[cfg(target_os = "macos")]
    let builder = builder.menu(|app| build_app_menu(app));
    // A page that loads while zoomed or in full screen (reload, full screen restored at launch) gets the
    // state too: Started covers the new document early, Finished once its scripts have run.
    #[cfg(target_os = "macos")]
    let builder = builder.on_page_load(|webview, _payload| {
        if webview.label() == "main" {
            if let Some(win) = webview.app_handle().get_webview_window("main") {
                push_shell_state(&win);
            }
        }
    });

    builder
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _shortcut, event| {
                    if event.state() == ShortcutState::Pressed {
                        toggle_main_window(app);
                    }
                })
                .build(),
        )
        .setup(|app| {
            let data_dir = app
                .path()
                .app_data_dir()
                .unwrap_or_else(|_| dirs::data_local_dir().unwrap_or_else(|| PathBuf::from(".")).join("Shiel"));
            let static_dir = resolve_static_dir(app.handle());
            let resource_dir = app.path().resource_dir().ok();

            let state = AppState::with_resource_dir(data_dir, static_dir, resource_dir)
                .map_err(|e| std::io::Error::new(std::io::ErrorKind::Other, e))?;
            state.set_app_handle(app.handle().clone());

            // Register global quick-toggle shortcut (best effort; never fatal if taken by another app)
            let _ = app.global_shortcut().register("CmdOrCtrl+Shift+Space");

            // Linux: the tray library can panic when no indicator host is running; the app must
            // still open (it has no hide-to-tray there, so a missing tray costs nothing).
            #[cfg(target_os = "linux")]
            {
                let (h, st) = (app.handle().clone(), state.clone());
                if std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| setup_tray(&h, st))).is_err() {
                    tracing::warn!("system tray unavailable; continuing without it");
                }
            }
            #[cfg(not(target_os = "linux"))]
            let _ = setup_tray(app.handle(), state.clone());
            updater::start(app.handle().clone(), state.clone());

            #[cfg(target_os = "macos")]
            {
                let menu_state = state.clone();
                app.on_menu_event(move |app, event| {
                    handle_app_menu_event(app, &menu_state, event.id().as_ref());
                });
            }

            let state_for_server = state.clone();
            let app_handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                match gateway::start_server(state_for_server.clone()).await {
                    Ok(port) => {
                        if let Err(e) = app_handle.add_capability(gateway_drag_capability(port)) {
                            tracing::warn!("Failed to register gateway drag capability: {e}");
                        }
                        sync::spawn_background_loops(state_for_server.clone());
                        let boot_url = format!(
                            "http://127.0.0.1:{port}/?_ft={}",
                            state_for_server.auth_token
                        );
                        if let Some(win) = app_handle.get_webview_window("main") {
                            if let Ok(parsed) = url::Url::parse(&boot_url) {
                                let _ = win.navigate(parsed);
                            }
                            let _ = win.show();
                            let _ = win.set_focus();
                        }
                        maybe_prewarm_setup(state_for_server.clone());
                    }
                    Err(e) => {
                        tracing::error!("Failed to start local gateway: {e}");
                        // Don't leave the user with an invisible app: show a plain message on the boot page.
                        if let Some(win) = app_handle.get_webview_window("main") {
                            let _ = win.eval(
                                "document.body.textContent=\"Shiel couldn't start. Quit Shiel and open it again. If this keeps happening, restart your computer.\";document.body.style.padding='24px';document.body.style.textAlign='center'",
                            );
                            let _ = win.show();
                            let _ = win.set_focus();
                        }
                    }
                }
            });

            // Keep app running in tray when main window is closed on macOS so sync & notifications continue
            if let Some(main_win) = app.get_webview_window("main") {
                let win_clone = main_win.clone();
                // Before the window is first shown, so the lights are never seen out of place.
                #[cfg(target_os = "macos")]
                if let Ok(ns_window) = main_win.ns_window() {
                    traffic_lights::install(ns_window);
                }
                main_win.on_window_event(move |event| {
                    // macOS: the page rounds its corners and clears the traffic lights except in full screen,
                    // which it can't tell from a zoomed window on its own.
                    #[cfg(target_os = "macos")]
                    if matches!(event, WindowEvent::Resized(_) | WindowEvent::Focused(true)) {
                        push_shell_state(&win_clone);
                    }
                    if let WindowEvent::CloseRequested { api, .. } = event {
                        #[cfg(target_os = "macos")]
                        {
                            api.prevent_close();
                            let _ = win_clone.hide();
                        }
                        #[cfg(not(target_os = "macos"))]
                        {
                            let _ = (&api, &win_clone);
                        }
                    }
                });
            }

            Ok(())
        })
        .build(app_context())
        .expect("error while building Shiel Desktop")
        .run(|app, event| {
            // macOS: clicking the Dock icon while the window is hidden should bring it back.
            #[cfg(target_os = "macos")]
            if let tauri::RunEvent::Reopen { .. } = event {
                focus_main_window(app);
            }
            #[cfg(not(target_os = "macos"))]
            let _ = (app, event);
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn webkit_workarounds_respect_user_env_and_gpu() {
        let none = |_: &str| false;
        // GPU present: only DMA-BUF is turned off.
        assert_eq!(webkit_env_workarounds(true, none), vec![("WEBKIT_DISABLE_DMABUF_RENDERER", "1")]);
        // No render node (VM / software GL): compositing goes off too.
        assert_eq!(webkit_env_workarounds(false, none).len(), 2);
        // A variable the user set is never overridden.
        let set_dmabuf = |k: &str| k == "WEBKIT_DISABLE_DMABUF_RENDERER";
        assert_eq!(
            webkit_env_workarounds(false, set_dmabuf),
            vec![("WEBKIT_DISABLE_COMPOSITING_MODE", "1")]
        );
        // Opt-out wins over everything.
        assert!(webkit_env_workarounds(false, |k| k == "SHIEL_WEBKIT_NO_WORKAROUNDS").is_empty());
    }

    #[test]
    fn zoom_steps_clamp_and_reset() {
        assert_eq!(next_zoom(1.0, 1), 1.1);
        assert_eq!(next_zoom(1.1, 1), 1.2);
        assert_eq!(next_zoom(1.0, -1), 0.9);
        assert_eq!(next_zoom(0.5, -1), 0.5);
        assert_eq!(next_zoom(2.0, 1), 2.0);
        assert_eq!(next_zoom(1.7, 0), 1.0);
        let mut z = 1.0;
        for _ in 0..30 {
            z = next_zoom(z, 1);
        }
        assert_eq!(z, 2.0);
    }

    #[test]
    fn menu_ids_map_to_actions() {
        assert_eq!(menu_action("app_zoom_in"), Some(MenuAction::Zoom(1)));
        assert_eq!(menu_action("app_zoom_reset"), Some(MenuAction::Zoom(0)));
        assert_eq!(menu_action("app_quit"), Some(MenuAction::Quit));
        assert_eq!(menu_action("quit"), None);
        for id in ["app_new_chat", "app_settings", "app_palette", "app_find", "app_sidebar", "app_side_panel"] {
            assert!(matches!(menu_action(id), Some(MenuAction::Js(_))), "{id}");
        }
    }

    #[test]
    fn page_actions_fall_back_for_older_servers() {
        // Tray and menu share these: use the new contract, fall back to the old hooks.
        assert!(JS_NEW_PRIMARY.contains("ShielActions?.newPrimary") && JS_NEW_PRIMARY.contains("newChatTop"));
        assert!(JS_OPEN_PALETTE.contains("ShielActions?.openPalette") && JS_OPEN_PALETTE.contains("ShielDesktop?.openSearch"));
    }

    #[test]
    fn prewarm_only_when_unconfigured() {
        if std::env::var("SHIEL_DESKTOP_NO_PREWARM").map(|v| !v.trim().is_empty() && v != "0").unwrap_or(false) {
            return;
        }
        let mut cfg = crate::config::DesktopConfig::default();
        assert!(should_prewarm_setup(&cfg));
        cfg.server_url = "http://127.0.0.1:8090".into();
        assert!(!should_prewarm_setup(&cfg));
    }

    #[test]
    fn gateway_drag_capability_allows_only_drag_and_maximize_on_main_gateway_origin() {
        use tauri::ipc::Origin;

        let mut ctx = app_context();
        let auth = ctx.runtime_authority_mut();

        // Local boot splash (`tauri://localhost`) has drag + maximize via default.json.
        assert!(auth
            .resolve_access("plugin:window|start_dragging", "main", "main", &Origin::Local)
            .is_some());
        assert!(auth
            .resolve_access(
                "plugin:window|internal_toggle_maximize",
                "main",
                "main",
                &Origin::Local
            )
            .is_some());

        let gateway_root = Origin::Remote {
            url: url::Url::parse("http://127.0.0.1:18490/").unwrap(),
        };
        let gateway_setup = Origin::Remote {
            url: url::Url::parse("http://127.0.0.1:18490/setup?embedded=1").unwrap(),
        };
        let wrong_port = Origin::Remote {
            url: url::Url::parse("http://127.0.0.1:18491/").unwrap(),
        };
        let external = Origin::Remote {
            url: url::Url::parse("https://example.com/").unwrap(),
        };

        // Before adding the runtime capability, the loopback gateway cannot call window drag IPC.
        assert!(auth
            .resolve_access("plugin:window|start_dragging", "main", "main", &gateway_root)
            .is_none());

        auth.add_capability(gateway_drag_capability(18490))
            .expect("add gateway drag capability");

        // Exact gateway origin on `main` can drag and double-click maximize on both `/` and `/setup`.
        for origin in [&gateway_root, &gateway_setup] {
            assert!(auth
                .resolve_access("plugin:window|start_dragging", "main", "main", origin)
                .is_some());
            assert!(auth
                .resolve_access(
                    "plugin:window|internal_toggle_maximize",
                    "main",
                    "main",
                    origin
                )
                .is_some());
        }

        // Different port, external origins, other windows, and unrelated commands stay denied.
        assert!(auth
            .resolve_access("plugin:window|start_dragging", "main", "main", &wrong_port)
            .is_none());
        assert!(auth
            .resolve_access("plugin:window|start_dragging", "main", "main", &external)
            .is_none());
        assert!(auth
            .resolve_access("plugin:window|start_dragging", "auth", "auth", &gateway_root)
            .is_none());
        assert!(auth
            .resolve_access("plugin:opener|open_url", "main", "main", &gateway_root)
            .is_none());
    }

    #[test]
    fn auth_poll_never_gives_up() {
        assert_eq!(auth_poll_delay(0), Duration::from_millis(800));
        assert_eq!(auth_poll_delay(1000), Duration::from_secs(2));
        assert_eq!(auth_poll_delay(u32::MAX), Duration::from_secs(2));
    }
}
