//! Position of the macOS window buttons (the "traffic lights").
//!
//! The lights are AppKit views with a fixed size in window points, while View > Zoom scales the page
//! under them. So the shell, not `tauri.conf.json` (whose `trafficLightPosition` is fixed, and which wry
//! re-applies on every redraw), keeps them centred on the page's title strip at any zoom: x stays
//! [`LIGHTS_X`], the centre is [`center_from_top`]. The page keeps its first control clear of them with
//! `--desk-zoom` and `--desk-lights-end`, set by [`shell_state_js`].
//!
//! AppKit puts the buttons back where it wants them on resize, on a title change and on leaving full
//! screen, so on macOS [`install`] also watches their frames and moves them back in the same pass
//! (synchronous notifications, so nothing is drawn in between). In full screen they are left alone.

/// Height of the page's title strip in CSS px (`--bar-h` in `static/shiel.css`).
pub const STRIP_HEIGHT: f64 = 48.0;
/// Left edge of the close button in window points.
pub const LIGHTS_X: f64 = 18.0;

/// The strip's smallest height in window points: WebKit never draws the root font under 9pt, and `--bar-h`
/// is in rem, so below 56% zoom the strip stops shrinking (measured: 27pt at 50%).
const STRIP_MIN_POINTS: f64 = 27.0;

/// Distance in window points from the top of the window to the strip's centre at `zoom`.
pub fn center_from_top(zoom: f64) -> f64 {
    (STRIP_HEIGHT * zoom).max(STRIP_MIN_POINTS) / 2.0
}

/// Frame `(x, y)` in window points (origin bottom-left, as AppKit) of the `index`-th button.
pub fn button_origin(index: usize, spacing: f64, button_height: f64, window_height: f64, zoom: f64) -> (f64, f64) {
    (LIGHTS_X + index as f64 * spacing, window_height - center_from_top(zoom) - button_height / 2.0)
}

/// Height of the title bar container that holds the buttons: the strip, never less than a button.
pub fn container_height(button_height: f64, zoom: f64) -> f64 {
    (2.0 * center_from_top(zoom)).max(button_height)
}

/// Script telling whatever page the window shows about zoom, full screen and the lights. It only touches
/// `<html>` (and calls `ShielDesktop.setFullscreen` where desktop.js is loaded), so it is safe on any page.
pub fn shell_state_js(zoom: f64, fullscreen: bool, lights_end: Option<f64>) -> String {
    let end = lights_end
        .map(|e| format!("r.style.setProperty('--desk-lights-end','{e}px');"))
        .unwrap_or_default();
    format!(
        "(()=>{{const r=document.documentElement;if(!r)return;r.style.setProperty('--desk-zoom','{zoom}');{end}\
         r.classList.toggle('desk-fullscreen',{fullscreen});window.ShielDesktop?.setFullscreen?.({fullscreen})}})()"
    )
}

#[cfg(target_os = "macos")]
pub use mac::{apply, install};

#[cfg(target_os = "macos")]
mod mac {
    use super::*;
    use block2::RcBlock;
    use objc2::rc::Retained;
    use objc2::MainThreadMarker;
    use objc2_app_kit::{
        NSButton, NSView, NSViewFrameDidChangeNotification, NSWindow, NSWindowButton,
        NSWindowDidBecomeKeyNotification, NSWindowDidExitFullScreenNotification, NSWindowDidResizeNotification,
        NSWindowStyleMask,
    };
    use objc2_foundation::{NSNotification, NSNotificationCenter, NSNotificationName, NSPoint, NSRect, NSSize};
    use std::cell::{Cell, RefCell};
    use std::ptr::NonNull;

    struct Lights {
        window: Retained<NSWindow>,
        buttons: [Retained<NSButton>; 3],
        /// Distance between two buttons' left edges, read once before anything moved them.
        spacing: f64,
    }

    thread_local! {
        static LIGHTS: RefCell<Option<std::rc::Rc<Lights>>> = const { RefCell::new(None) };
        static ZOOM: Cell<f64> = const { Cell::new(1.0) };
        static PLACING: Cell<bool> = const { Cell::new(false) };
    }

    /// Start keeping the buttons of `ns_window` in place. Main thread only; call once, before the window is
    /// shown. Returns where the lights end in window points (for [`shell_state_js`]).
    pub fn install(ns_window: *mut std::ffi::c_void) -> Option<f64> {
        MainThreadMarker::new()?;
        let window: Retained<NSWindow> = unsafe { Retained::retain(ns_window.cast::<NSWindow>()) }?;
        let close = window.standardWindowButton(NSWindowButton::CloseButton)?;
        let minimize = window.standardWindowButton(NSWindowButton::MiniaturizeButton)?;
        let zoom = window.standardWindowButton(NSWindowButton::ZoomButton)?;
        let spacing = minimize.frame().origin.x - close.frame().origin.x;
        let titlebar = unsafe { close.superview() }?;
        let container = unsafe { titlebar.superview() }?;
        let lights = std::rc::Rc::new(Lights { window, buttons: [close, minimize, zoom], spacing });
        LIGHTS.with(|l| *l.borrow_mut() = Some(lights.clone()));

        // Observers live as long as the app (the main window is hidden, never closed).
        let block = RcBlock::new(|_: NonNull<NSNotification>| place());
        let center = NSNotificationCenter::defaultCenter();
        let watch = |name: &NSNotificationName, object: &objc2::runtime::AnyObject| {
            let token = unsafe { center.addObserverForName_object_queue_usingBlock(Some(name), Some(object), None, &block) };
            std::mem::forget(token);
        };
        unsafe {
            for name in [NSWindowDidResizeNotification, NSWindowDidExitFullScreenNotification, NSWindowDidBecomeKeyNotification] {
                watch(name, &lights.window);
            }
            let views: [&NSView; 5] = [&lights.buttons[0], &lights.buttons[1], &lights.buttons[2], &titlebar, &container];
            for view in views {
                view.setPostsFrameChangedNotifications(true);
                watch(NSViewFrameDidChangeNotification, view);
            }
        }
        place();
        Some(lights_end(&lights))
    }

    /// Move the buttons for `zoom` and return where they end.
    pub fn apply(zoom: f64) -> Option<f64> {
        MainThreadMarker::new()?;
        ZOOM.set(zoom);
        place();
        LIGHTS.with(|l| l.borrow().as_deref().map(lights_end))
    }

    fn lights_end(l: &Lights) -> f64 {
        LIGHTS_X + 2.0 * l.spacing + l.buttons[2].frame().size.width
    }

    /// Put container and buttons where they belong. Only sets frames that differ, and ignores the
    /// notifications its own changes post, so it cannot loop.
    fn place() {
        let Some(l) = LIGHTS.with(|l| l.borrow().clone()) else { return };
        if l.window.styleMask().contains(NSWindowStyleMask::FullScreen) || PLACING.replace(true) {
            return;
        }
        let zoom = ZOOM.get();
        let window_height = l.window.frame().size.height;
        let button_height = l.buttons[0].frame().size.height;
        // In full screen the buttons move to another window; leave them there.
        let ours = |v: &NSView| v.window().is_some_and(|w| std::ptr::eq(&*w, &*l.window));
        if let Some(container) = unsafe { l.buttons[0].superview().and_then(|t| t.superview()) }.filter(|c| ours(c)) {
            let mut rect = container.frame();
            let height = container_height(button_height, zoom);
            let want = NSRect::new(NSPoint::new(rect.origin.x, window_height - height), NSSize::new(rect.size.width, height));
            if differs(rect, want) {
                rect = want;
                container.setFrame(rect);
            }
        }
        for (i, button) in l.buttons.iter().enumerate() {
            let Some(parent) = unsafe { button.superview() }.filter(|p| ours(p)) else { continue };
            let (x, y) = button_origin(i, l.spacing, button.frame().size.height, window_height, zoom);
            let in_window = NSRect::new(NSPoint::new(x, y), button.frame().size);
            let want = parent.convertRect_fromView(in_window, None);
            if differs(button.frame(), want) {
                button.setFrameOrigin(want.origin);
            }
        }
        PLACING.set(false);
    }

    fn differs(a: NSRect, b: NSRect) -> bool {
        let close = |p: f64, q: f64| (p - q).abs() < 0.25;
        !(close(a.origin.x, b.origin.x)
            && close(a.origin.y, b.origin.y)
            && close(a.size.width, b.size.width)
            && close(a.size.height, b.size.height))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lights_stay_centred_on_the_strip_at_every_zoom() {
        for zoom in [0.6, 0.8, 1.0, 1.3, 1.5, 2.0] {
            let (x, y) = button_origin(0, 23.0, 14.0, 800.0, zoom);
            assert_eq!(x, 18.0);
            assert!((800.0 - (y + 7.0) - 24.0 * zoom).abs() < 1e-9, "zoom {zoom}");
        }
        assert_eq!(button_origin(2, 23.0, 14.0, 800.0, 1.0).0, 64.0);
        // Below 56% WebKit's minimum font size holds the strip at 27pt.
        assert_eq!(center_from_top(0.5), 13.5);
    }

    #[test]
    fn container_covers_the_strip_but_never_less_than_a_button() {
        assert_eq!(container_height(14.0, 1.0), 48.0);
        assert_eq!(container_height(14.0, 2.0), 96.0);
        assert_eq!(container_height(14.0, 0.25), 27.0);
        assert_eq!(container_height(40.0, 0.5), 40.0);
    }

    #[test]
    fn page_script_carries_the_state_and_works_without_desktop_js() {
        let js = shell_state_js(1.3, true, Some(70.0));
        assert!(js.contains("'--desk-zoom','1.3'"));
        assert!(js.contains("'--desk-lights-end','70px'"));
        assert!(js.contains("classList.toggle('desk-fullscreen',true)"));
        assert!(js.contains("window.ShielDesktop?.setFullscreen?.(true)"));
        assert!(!shell_state_js(1.0, false, None).contains("lights-end"));
    }
}
