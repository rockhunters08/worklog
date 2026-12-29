//! Worklog desktop shell: a native window (system WebView) around the
//! local Worklog server, which it starts and stops itself.
//!
//! - The window opens on a bundled "starting" page, then navigates to
//!   http://127.0.0.1:<port>/desk once the server answers.
//! - The server is this repo's `python -m desk`, run with the repo's .venv python
//!   (or python3) and the port from worklog.toml, the same as ./desk.sh. A desk
//!   already listening on that port (./desk.sh) is reused and left running.
//! - Links to anything but the local server open in the default browser.
//! - The repo is the one this app was built from, or WORKLOG_REPO at build
//!   time; WORKLOG_DIR overrides it at run time.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::env;
use std::fs::OpenOptions;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{mpsc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use std::collections::HashSet;

use tauri::image::Image;
use tauri::menu::{CheckMenuItemBuilder, MenuBuilder, MenuItemBuilder, SubmenuBuilder};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, PhysicalPosition, RunEvent, Url, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_autostart::{MacosLauncher, ManagerExt};

struct Desk {
    dir: PathBuf,
    /// the server process, when this app started it
    child: Mutex<Option<Child>>,
    url: Mutex<Option<String>>,
    /// notifications on (the View menu item; kept in prefs.json)
    notify: Mutex<bool>,
}

const POPOVER_W: f64 = 380.0;
const POPOVER_H: f64 = 760.0;

/// The menu-bar icon: an 18 pt "desk" drawn into an RGBA buffer at 2x, as a
/// template image (black with alpha; macOS tints it), so no image file and no
/// image-decoding feature are needed.
fn tray_image() -> Image<'static> {
    const W: usize = 36;
    const H: usize = 36;
    let mut px = vec![0u8; W * H * 4];
    let mut on = |x: usize, y: usize| {
        let i = (y * W + x) * 4;
        px[i + 3] = 255;
    };
    for y in 0..H {
        for x in 0..W {
            let top = (9..=14).contains(&y) && (3..=32).contains(&x);          // the desk top
            let legs = (14..=29).contains(&y) && ((5..=9).contains(&x) || (26..=30).contains(&x));
            let drawer = (16..=20).contains(&y) && (13..=22).contains(&x);     // a drawer front
            if top || legs || drawer {
                on(x, y);
            }
        }
    }
    Image::new_owned(px, W as u32, H as u32)
}

fn prefs_path(app: &AppHandle) -> Option<PathBuf> {
    app.path().app_config_dir().ok().map(|d| d.join("prefs.json"))
}

fn load_notify(app: &AppHandle) -> bool {
    prefs_path(app)
        .and_then(|p| std::fs::read_to_string(p).ok())
        .map(|s| !s.contains("\"notify\": false") && !s.contains("\"notify\":false"))
        .unwrap_or(true)
}

fn save_notify(app: &AppHandle, on: bool) {
    if let Some(p) = prefs_path(app) {
        if let Some(d) = p.parent() {
            let _ = std::fs::create_dir_all(d);
        }
        let _ = std::fs::write(p, format!("{{\"notify\": {on}}}\n"));
    }
}

/// A macOS notification through osascript: no plugin, no entitlement. The
/// text is passed as arguments, never spliced into the script.
fn notify(title: &str, body: &str) {
    let child = Command::new("osascript")
        .args(["-e", "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run", title, body])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
    if let Ok(mut c) = child {
        thread::spawn(move || { let _ = c.wait(); });     // reaped off the polling thread; no zombies
    }
}

/// Show the popover under the tray icon (position and rect in physical
/// pixels, from the click), or hide it if it is showing.
fn toggle_popover(app: &AppHandle, pos: PhysicalPosition<f64>, rect_h: f64) {
    let Some(win) = app.get_webview_window("popover") else { return };
    if win.is_visible().unwrap_or(false) && win.is_focused().unwrap_or(false) {
        let _ = win.hide();
        return;
    }
    let monitor = app.monitor_from_point(pos.x, pos.y).ok().flatten();
    let scale = monitor.as_ref().map(|m| m.scale_factor()).unwrap_or(win.scale_factor().unwrap_or(2.0));
    let (w, mut h) = (POPOVER_W * scale, POPOVER_H * scale);
    let mut x = pos.x - w / 2.0;
    let mut y = pos.y + rect_h.max(0.0) + 4.0 * scale;
    if let Some(m) = &monitor {                       // keep it on, and inside, the monitor that was clicked
        let area = m.work_area();
        let (ax, ay) = (area.position.x as f64, area.position.y as f64);
        let (aw, ah) = (area.size.width as f64, area.size.height as f64);
        let room = (ay + ah - y - 8.0 * scale).max(240.0 * scale);
        h = h.min(room);
        x = x.max(ax).min((ax + aw - w).max(ax));
        y = y.max(ay).min((ay + ah - h).max(ay));
    }
    let _ = win.set_size(tauri::PhysicalSize::new(w as u32, h as u32));   // every time: a taller display gets the full height back
    let _ = win.set_position(PhysicalPosition::new(x, y));
    let _ = win.show();
    let _ = win.set_focus();
    let _ = win.eval("if (typeof load === 'function') load()");
}

/// What the tray and the badge show, read from the server every 5 s; new
/// needs-you items, newly mergeable PRs and a low disk become notifications.
fn watch(app: AppHandle, port: u16) {
    thread::spawn(move || {
        let mut seen_needs: Option<HashSet<String>> = None;
        let mut seen_ready: Option<HashSet<String>> = None;
        let mut said_low = false;
        loop {
            if let Some((200, body)) = http_get_body(port, "/api/desk/popover") {
                if let Ok(v) = serde_json::from_str::<serde_json::Value>(&body) {
                    let needs: Vec<&serde_json::Value> = v["needs"].as_array().map(|a| a.iter().collect()).unwrap_or_default();
                    let n = v["needs_total"].as_i64().unwrap_or(needs.len() as i64);
                    if let Some(tray) = app.tray_by_id("desk") {
                        let _ = tray.set_title(if n > 0 { Some(format!(" {n}")) } else { None::<String> });
                    }
                    if let Some(main) = app.get_webview_window("main") {
                        let _ = main.set_badge_count(if n > 0 { Some(n) } else { None });
                    }
                    let notify_on = *app.state::<Desk>().notify.lock().unwrap();
                    let ids: HashSet<String> = v["needs_ids"].as_array()
                        .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
                        .unwrap_or_else(|| needs.iter().filter_map(|x| x["sid"].as_str().map(String::from)).collect());
                    if let Some(prev) = &seen_needs {
                        if notify_on {
                            for x in &needs {
                                let sid = x["sid"].as_str().unwrap_or("");
                                if !prev.contains(sid) {
                                    let name = x["name"].as_str().unwrap_or("A session");
                                    let state = x["state"].as_str().unwrap_or("needs you");
                                    let summary = x["summary"].as_str().unwrap_or("");
                                    notify(&format!("{name}: {state}"), summary);
                                }
                            }
                        }
                    }
                    seen_needs = Some(ids);
                    let ready: HashSet<String> = v["ready_ids"].as_array()
                        .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
                        .unwrap_or_else(|| v["ready"].as_array().map(|a| a.iter().filter_map(|x| x["key"].as_str().map(String::from)).collect()).unwrap_or_default());
                    if let Some(prev) = &seen_ready {
                        if notify_on {
                            for x in v["ready"].as_array().unwrap_or(&vec![]) {
                                let key = x["key"].as_str().unwrap_or("");
                                if !prev.contains(key) {
                                    notify(&format!("{key} is ready to merge"), x["title"].as_str().unwrap_or(""));
                                }
                            }
                        }
                    }
                    seen_ready = Some(ready);
                    let disk_error = v["disk"]["error"].as_str().map(|e| !e.is_empty()).unwrap_or(false);
                    if !disk_error {                      // a failed reading keeps the episode as it was
                        let low = v["disk"]["low"].as_bool().unwrap_or(false);
                        if low && !said_low && notify_on {
                            let free = v["disk"]["free"].as_f64().unwrap_or(0.0) / 1e9;
                            notify("Disk is low", &format!("{free:.1} GB free. Open Disk in Worklog."));
                        }
                        said_low = low;
                    }
                }
            }
            thread::sleep(Duration::from_secs(5));
        }
    });
}

/// The popover's own navigation: a link into the desk opens it in the main
/// window; the popover itself only ever shows /popover.
fn popover_navigation(app: AppHandle) -> impl Fn(&Url) -> bool + Send {
    move |url: &Url| {
        let p = url.path();
        if p == "/popover" {
            return true;
        }
        if let Some(pop) = app.get_webview_window("popover") {
            let _ = pop.hide();
        }
        if url.fragment() == Some("close-popover") {
            return false;
        }
        match nav_for(url) {
            Nav::Window => {
                if let Some(main) = app.get_webview_window("main") {
                    let _ = main.navigate(url.clone());
                    let _ = main.show();
                    let _ = main.unminimize();
                    let _ = main.set_focus();
                }
            }
            Nav::Browser => open_external(url.as_str()),
        }
        false
    }
}

fn build_popover(app: &AppHandle, base: &str) {
    if app.get_webview_window("popover").is_some() {
        return;
    }
    let Ok(url) = Url::parse(&format!("{}/popover", base.trim_end_matches("/desk"))) else { return };
    let built = WebviewWindowBuilder::new(app, "popover", WebviewUrl::External(url))
        .title("Worklog")
        .inner_size(POPOVER_W, POPOVER_H)
        .decorations(false)
        .resizable(false)
        .always_on_top(true)
        .skip_taskbar(true)
        .visible(false)
        .initialization_script(LINKS_JS)
        .on_navigation(popover_navigation(app.clone()))
        .build();
    if let Ok(win) = built {
        let w = win.clone();
        win.on_window_event(move |e| match e {
            WindowEvent::Focused(false) => { let _ = w.hide(); }
            WindowEvent::CloseRequested { api, .. } => { api.prevent_close(); let _ = w.hide(); }   // Window > Close hides, never destroys
            _ => {}
        });
    }
}

/// Links that leave the local server (GitHub PRs, claude.ai) carry
/// target="_blank", which a WebView ignores: turn them into navigations so
/// `allow_navigation` can hand them to the browser.
const LINKS_JS: &str = r#"
document.addEventListener("click", function (e) {
  var a = e.target && e.target.closest ? e.target.closest("a[href]") : null;
  if (!a) return;
  var u = new URL(a.getAttribute("href"), location.href);
  if (u.origin !== location.origin && /^https?:$/.test(u.protocol)) {
    e.preventDefault(); e.stopPropagation(); location.href = u.href;
  }
}, true);
"#;

fn repo_dir() -> PathBuf {
    if let Ok(d) = env::var("WORKLOG_DIR") {
        return PathBuf::from(d);
    }
    // WORKLOG_REPO at build time (a build from a worktree that should
    // still run the main checkout), else desktop/src-tauri -> the repo root
    if let Some(d) = option_env!("WORKLOG_REPO") {
        return PathBuf::from(d);
    }
    let here = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    here.canonicalize().unwrap_or(here)
}

/// An app started from Finder or at login gets PATH=/usr/bin:/bin:/usr/sbin:/sbin.
/// The server needs `claude` (and later gh, tmux, docker): use the login
/// shell's PATH, then this process's, then the usual install locations.
fn login_path() -> String {
    let shell = env::var("SHELL").unwrap_or_else(|_| "/bin/zsh".into());
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let out = Command::new(shell)
            .args(["-l", "-c", "printf %s \"$PATH\""])
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .output()
            .ok()
            .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string());
        let _ = tx.send(out);
    });
    let from_shell = rx.recv_timeout(Duration::from_secs(5)).ok().flatten().unwrap_or_default();
    let home = env::var("HOME").unwrap_or_default();
    let fallbacks = [format!("{home}/.local/bin"), "/opt/homebrew/bin".into(), "/usr/local/bin".into()];
    let current = env::var("PATH").unwrap_or_default();
    let mut parts: Vec<String> = Vec::new();
    for p in from_shell.split(':').chain(current.split(':')).map(String::from).chain(fallbacks) {
        if !p.is_empty() && !parts.contains(&p) {
            parts.push(p);
        }
    }
    parts.join(":")
}

fn python_for(dir: &Path) -> PathBuf {
    let venv = dir.join(".venv/bin/python");
    if venv.exists() {
        venv
    } else {
        PathBuf::from("python3")
    }
}

/// A Command for the repo's python, with an environment that does not leak
/// the variables of whatever launched the app (an IDE, a Claude session).
fn python_cmd(dir: &Path, python: &Path, path: &str) -> Command {
    let mut cmd = Command::new(python);
    cmd.current_dir(dir).env("PATH", path).stdin(Stdio::null());
    for (k, _) in env::vars() {
        if k == "CLAUDECODE" || k.starts_with("CLAUDE_CODE_") || k.starts_with("CURSOR_") || k.starts_with("VSCODE_") {
            cmd.env_remove(k);
        }
    }
    cmd
}

fn configured_port(dir: &Path, python: &Path, path: &str) -> Result<u16, String> {
    if let Ok(p) = env::var("WL_PORT") {
        return p.parse().map_err(|_| format!("WL_PORT={p} is not a port"));
    }
    let out = python_cmd(dir, python, path)
        .args(["-c", "import sys; sys.path.insert(0, '.'); from desk.config import CFG; print(CFG['server']['port'])"])
        .output()
        .map_err(|e| format!("could not run {}: {e}", python.display()))?;
    if !out.status.success() {
        return Err(format!(
            "reading the port from worklog.toml failed:\n{}",
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }
    let text = String::from_utf8_lossy(&out.stdout).trim().to_string();
    text.parse().map_err(|_| format!("unexpected port {text:?} from worklog.toml"))
}

/// A tiny HTTP GET to the local server: (status, start of the body).
/// (status, the whole response text) with the response capped: enough for
/// the startup probes, which only look at the status and the page's title.
fn http_get(port: u16, path: &str) -> Option<(u16, String)> {
    let (code, text) = http_fetch(port, path, Some(16 * 1024))?;
    Some((code, text))
}

/// (status, body) of a GET, the body complete and split from the headers:
/// what the tray poll parses as JSON.
fn http_get_body(port: u16, path: &str) -> Option<(u16, String)> {
    let (code, text) = http_fetch(port, path, None)?;
    Some((code, split_body(&text).to_string()))
}

fn http_fetch(port: u16, path: &str, cap: Option<u64>) -> Option<(u16, String)> {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut s = TcpStream::connect_timeout(&addr, Duration::from_millis(500)).ok()?;
    s.set_read_timeout(Some(Duration::from_secs(5))).ok()?;
    write!(s, "GET {path} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n\r\n").ok()?;
    let mut buf = Vec::new();
    match cap {
        Some(n) => { let _ = s.take(n).read_to_end(&mut buf); }
        None => { let _ = s.read_to_end(&mut buf); }
    }
    let text = String::from_utf8_lossy(&buf).to_string();
    let code = text.split_whitespace().nth(1)?.parse().ok()?;
    Some((code, text))
}

fn split_body(response: &str) -> &str {
    match response.find("\r\n\r\n") {
        Some(i) => &response[i + 4..],
        None => response,
    }
}

/// A Worklog server on the port started from `dir`: a server from another
/// checkout would run other code against this one's settings and caches.
fn is_desk(port: u16, dir: &Path) -> bool {
    matches!(http_get(port, "/desk"), Some((200, body)) if serves_dir(&body, dir))
}

fn serves_dir(page: &str, dir: &Path) -> bool {
    let dir = std::fs::canonicalize(dir).unwrap_or_else(|_| dir.to_path_buf());
    page.contains("<title>Worklog</title>")
        && page.contains(&format!("<meta name=\"wl-dir\" content=\"{}\">", html_escape(&dir.to_string_lossy())))
}

/// Python's html.escape(s, quote=True), which the server writes the folder with.
fn html_escape(s: &str) -> String {
    s.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;")
        .replace('"', "&quot;").replace('\'', "&#x27;")
}

fn listening(port: u16) -> bool {
    TcpStream::connect_timeout(&SocketAddr::from(([127, 0, 0, 1], port)), Duration::from_millis(300)).is_ok()
}

fn spawn_server(dir: &Path, python: &Path, path: &str, port: u16) -> Result<Child, String> {
    let log = OpenOptions::new()
        .create(true)
        .append(true)
        .open(dir.join("serve.log"))
        .map_err(|e| format!("cannot open serve.log: {e}"))?;
    let err = log.try_clone().map_err(|e| e.to_string())?;
    python_cmd(dir, python, path)
        .args(["-m", "desk", "-p", &port.to_string()])
        .stdout(log)
        .stderr(err)
        .spawn()
        .map_err(|e| format!("could not start {} -m desk: {e}", python.display()))
}

/// Find or start the server, then point the window at it. Runs on its own
/// thread so the window shows the "starting" page meanwhile.
fn boot(app: AppHandle) {
    thread::spawn(move || {
        let result = (|| -> Result<String, String> {
            let dir = app.state::<Desk>().dir.clone();
            if !dir.join("desk").join("__main__.py").exists() {
                return Err(format!("{} has no desk package; set WORKLOG_DIR to the repo", dir.display()));
            }
            let path = login_path();
            let python = python_for(&dir);
            let port = configured_port(&dir, &python, &path)?;
            if listening(port) {
                if !is_desk(port, &dir) {
                    return Err(format!("port {port} is in use by something other than Worklog from {}; \
                                        stop it, or set [server] port in worklog.toml", dir.display()));
                }
            } else {
                let child = spawn_server(&dir, &python, &path, port)?;
                *app.state::<Desk>().child.lock().unwrap() = Some(child);
                let deadline = Instant::now() + Duration::from_secs(30);
                while !is_desk(port, &dir) {
                    if let Some(c) = app.state::<Desk>().child.lock().unwrap().as_mut() {
                        if let Ok(Some(status)) = c.try_wait() {
                            return Err(format!("the server exited ({status}); see {}", dir.join("serve.log").display()));
                        }
                    }
                    if Instant::now() > deadline {
                        return Err(format!("the server did not answer within 30 s; see {}",
                                           dir.join("serve.log").display()));
                    }
                    thread::sleep(Duration::from_millis(200));
                }
            }
            Ok(format!("http://127.0.0.1:{port}/desk"))
        })();
        let Some(win) = app.get_webview_window("main") else { return };
        match result {
            Ok(url) => {
                *app.state::<Desk>().url.lock().unwrap() = Some(url.clone());
                if let Ok(u) = Url::parse(&url) {
                    let port = u.port();
                    let _ = win.navigate(u);
                    build_popover(&app, &url);
                    if let Some(port) = port {
                        watch(app.clone(), port);
                    }
                }
            }
            Err(msg) => {
                let _ = win.eval(format!("window.__deskError({})", js_string(&msg)));
            }
        }
    });
}

fn js_string(s: &str) -> String {
    let mut out = String::from("\"");
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '<' => out.push_str("\\u003c"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// Where a navigation in the window goes.
#[derive(Debug, PartialEq)]
enum Nav {
    /// stays in the window: the desk, its API, the bundled "starting" page
    Window,
    /// opens in the default browser: other sites, and the local server's other
    /// pages (the Worklog catalog at /), which have no way back to the desk
    /// in a window without a toolbar
    Browser,
}

fn nav_for(url: &Url) -> Nav {
    match url.scheme() {
        "tauri" | "about" | "data" | "blob" => Nav::Window,
        "http" | "https" if matches!(url.host_str(), Some("127.0.0.1") | Some("localhost")) => {
            let p = url.path();
            // the server's desk aliases (desk.py: /desk, /desk/, /desk.html), its API and static files
            // exact aliases only: any other /desk/... path is a 404 that would replace the desk
            if matches!(p, "/desk" | "/desk/" | "/desk.html") || p.starts_with("/api/") {
                Nav::Window
            } else {
                Nav::Browser
            }
        }
        _ => Nav::Browser,
    }
}

fn allow_navigation(url: &Url) -> bool {
    match nav_for(url) {
        Nav::Window => true,
        Nav::Browser => {
            open_external(url.as_str());
            false
        }
    }
}

fn open_external(target: &str) {
    let _ = Command::new("open").arg(target).spawn();
}

/// Stop the server if this app started it: SIGTERM, then SIGKILL after 3 s.
fn stop_server(app: &AppHandle) {
    let Some(desk) = app.try_state::<Desk>() else { return };
    let mut guard = desk.child.lock().unwrap();
    if let Some(mut child) = guard.take() {
        let _ = Command::new("kill").arg(child.id().to_string()).status();
        let deadline = Instant::now() + Duration::from_secs(3);
        while Instant::now() < deadline {
            if let Ok(Some(_)) = child.try_wait() {
                return;
            }
            thread::sleep(Duration::from_millis(100));
        }
        let _ = child.kill();
        let _ = child.wait();
    }
}

fn build_menu(app: &tauri::App) -> tauri::Result<()> {
    let login_on = app.autolaunch().is_enabled().unwrap_or(false);
    let login = CheckMenuItemBuilder::with_id("login", "Launch at Login").checked(login_on).build(app)?;
    let app_menu = SubmenuBuilder::new(app, "Worklog")
        .about(None)
        .separator()
        .item(&login)
        .separator()
        .hide()
        .hide_others()
        .show_all()
        .separator()
        .quit()
        .build()?;
    let edit = SubmenuBuilder::new(app, "Edit")
        .undo()
        .redo()
        .separator()
        .cut()
        .copy()
        .paste()
        .select_all()
        .build()?;
    let reload = MenuItemBuilder::with_id("reload", "Reload").accelerator("CmdOrCtrl+R").build(app)?;
    let browser = MenuItemBuilder::with_id("browser", "Open in Browser").build(app)?;
    let log = MenuItemBuilder::with_id("log", "Show Server Log").build(app)?;
    let notify_on = load_notify(app.handle());
    *app.state::<Desk>().notify.lock().unwrap() = notify_on;
    let notify_item = CheckMenuItemBuilder::with_id("notify", "Notify Me").checked(notify_on).build(app)?;
    let view = SubmenuBuilder::new(app, "View")
        .item(&reload)
        .item(&browser)
        .separator()
        .item(&notify_item)
        .separator()
        .item(&log)
        .build()?;
    let window = SubmenuBuilder::new(app, "Window").minimize().maximize().separator().close_window().build()?;
    app.set_menu(MenuBuilder::new(app).items(&[&app_menu, &edit, &view, &window]).build()?)?;

    app.on_menu_event(move |app, event| match event.id().0.as_str() {
        "login" => {
            let auto = app.autolaunch();
            let want = !auto.is_enabled().unwrap_or(false);
            let _ = if want { auto.enable() } else { auto.disable() };
            let _ = login.set_checked(auto.is_enabled().unwrap_or(false));
        }
        "reload" => {
            if let Some(win) = app.get_webview_window("main") {
                let _ = win.eval("location.reload()");
            }
        }
        "browser" => {
            if let Some(url) = app.state::<Desk>().url.lock().unwrap().clone() {
                open_external(&url);
            }
        }
        "notify" => {
            let on = !*app.state::<Desk>().notify.lock().unwrap();
            *app.state::<Desk>().notify.lock().unwrap() = on;
            save_notify(app, on);
        }
        "log" => {
            let path = app.state::<Desk>().dir.join("serve.log");
            let _ = Command::new("open").arg("-t").arg(path).spawn();
        }
        _ => {}
    });
    Ok(())
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_autostart::init(MacosLauncher::LaunchAgent, None))
        .setup(|app| {
            app.manage(Desk { dir: repo_dir(), child: Mutex::new(None), url: Mutex::new(None), notify: Mutex::new(true) });
            build_menu(app)?;
            TrayIconBuilder::with_id("desk")
                .icon(tray_image())
                .icon_as_template(true)
                .tooltip("Worklog")
                .show_menu_on_left_click(false)
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click { position, rect, button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                        toggle_popover(tray.app_handle(), position, rect.size.to_physical::<f64>(1.0).height);
                    }
                })
                .build(app)?;
            let main = WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                .title("Worklog")
                .inner_size(1440.0, 940.0)
                .min_inner_size(900.0, 600.0)
                .initialization_script(LINKS_JS)
                .on_navigation(allow_navigation)
                .build()?;
            let m = main.clone();
            main.on_window_event(move |e| {
                if let WindowEvent::CloseRequested { api, .. } = e {
                    api.prevent_close();          // the tray and the Dock bring it back; Quit still quits
                    let _ = m.hide();
                }
            });
            boot(app.handle().clone());
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building Worklog")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                stop_server(app);
            }
        });
}


#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_server_from_this_folder_is_reused() {
        let here = std::env::temp_dir().join("wl \"a&b\"");
        std::fs::create_dir_all(&here).unwrap();
        let real = std::fs::canonicalize(&here).unwrap();
        let page = |d: &str| format!("<head>\n<meta name=\"wl-dir\" content=\"{d}\"><title>Worklog</title>");
        assert!(serves_dir(&page(&html_escape(&real.to_string_lossy())), &here));
        assert!(!serves_dir(&page("/Users/someone/code/worklog"), &here));
        assert!(!serves_dir("<title>Worklog</title>", &here));
    }

    fn nav(u: &str) -> Nav {
        nav_for(&Url::parse(u).unwrap())
    }

    #[test]
    fn the_window_shows_only_the_desk() {
        assert_eq!(nav("http://127.0.0.1:8787/desk"), Nav::Window);
        assert_eq!(nav("http://127.0.0.1:8787/desk#prs/o/r/1"), Nav::Window);
        assert_eq!(nav("http://127.0.0.1:8787/desk/"), Nav::Window);
        assert_eq!(nav("http://127.0.0.1:8787/desk.html"), Nav::Window);
        assert_eq!(nav("http://127.0.0.1:8787/api/desk/sessions"), Nav::Window);
        assert_eq!(nav("tauri://localhost/index.html"), Nav::Window);
        assert_eq!(nav("about:blank"), Nav::Window);
    }

    #[test]
    fn the_body_is_split_from_the_headers() {
        assert_eq!(split_body("HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n{\"a\": 1}"), "{\"a\": 1}");
        assert_eq!(split_body("{\"a\": 1}"), "{\"a\": 1}");
        assert!(serde_json::from_str::<serde_json::Value>(split_body("HTTP/1.0 200 OK\r\nX: y\r\n\r\n[1,2]")).is_ok());
    }

    #[test]
    fn the_tray_image_is_a_square_template_with_a_glyph() {
        let img = tray_image();
        assert_eq!((img.width(), img.height()), (36, 36));
        let rgba = img.rgba();
        let opaque = rgba.chunks(4).filter(|p| p[3] == 255).count();
        assert!(opaque > 200 && opaque < 36 * 36 / 2, "glyph covers {opaque} px");
        assert!(rgba.chunks(4).all(|p| p[0] == 0 && p[1] == 0 && p[2] == 0), "black only: macOS tints a template");
    }

    #[test]
    fn worklog_and_other_sites_go_to_the_browser() {
        assert_eq!(nav("http://127.0.0.1:8787/"), Nav::Browser);
        assert_eq!(nav("http://127.0.0.1:8787/#s/abc"), Nav::Browser);
        assert_eq!(nav("http://127.0.0.1:8787/desktop"), Nav::Browser);
        assert_eq!(nav("http://127.0.0.1:8787/desk/foo"), Nav::Browser);
        assert_eq!(nav("https://github.com/o/r/pull/1"), Nav::Browser);
        assert_eq!(nav("https://claude.ai/settings/usage"), Nav::Browser);
    }
}
