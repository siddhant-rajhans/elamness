// No console window on Windows in release builds.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! The Elamness desktop app.
//!
//! It shows the daemon's own web screen in a native window and keeps a count of
//! what needs you in the menu bar and on the Dock icon. It only ever talks to the
//! daemon on 127.0.0.1: no update checks, no analytics, nothing remote. The web
//! view keeps nothing on disk (incognito), so no session text lands in a cache.

use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Mutex;
use std::time::Duration;

use serde::Serialize;
use tauri::menu::{AboutMetadata, MenuBuilder, MenuItem, MenuItemBuilder, SubmenuBuilder};
use tauri::tray::TrayIconBuilder;
#[cfg(target_os = "macos")]
use tauri::RunEvent;
use tauri::{AppHandle, Manager, Url, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_notification::NotificationExt;
use tauri_plugin_opener::OpenerExt;

const DEFAULT_PORT: u16 = 7421;
const POLL: Duration = Duration::from_secs(3);
/// Polls in a row that may fail before the window goes back to the start page.
const FAILURES_BEFORE_START_PAGE: u32 = 3;

// ------------------------------------------------------------------ the daemon

#[derive(Clone, Debug)]
struct Daemon {
    home: PathBuf,
    port: u16,
    /// Whether the port was named or recorded. A daemon records it while it runs; without
    /// that, whatever listens on the usual port is another program.
    found: bool,
}

fn home_dir() -> PathBuf {
    let name = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
    std::env::var_os(name).map(PathBuf::from).unwrap_or_else(|| PathBuf::from("/"))
}

fn expand(path: &str) -> PathBuf {
    match path.strip_prefix("~/") {
        Some(rest) => home_dir().join(rest),
        None => PathBuf::from(path),
    }
}

/// A path for people to read: the home folder shown as ~.
fn tilde(path: &Path) -> String {
    match path.strip_prefix(home_dir()) {
        Ok(rest) => format!("~{}{}", std::path::MAIN_SEPARATOR, rest.display()),
        Err(_) => path.display().to_string(),
    }
}

fn argument(name: &str) -> Option<String> {
    let args: Vec<String> = std::env::args().collect();
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).cloned()
}

/// A folder named by an environment variable, when it is set.
fn named_folder(variable: &str) -> Option<PathBuf> {
    std::env::var(variable).ok().filter(|value| !value.is_empty()).map(|value| expand(&value))
}

/// Where the Windows installer put the app, when it brought a daemon of its own with it.
fn bundled() -> Option<PathBuf> {
    let folder = std::env::current_exe().ok()?.parent()?.to_path_buf();
    folder.join("runtime").join("python.exe").is_file().then_some(folder)
}

fn default_home() -> PathBuf {
    if cfg!(windows) {
        if let Some(local) = named_folder("LOCALAPPDATA") {
            return local.join("elamness");
        }
    }
    named_folder("XDG_STATE_HOME")
        .unwrap_or_else(|| expand("~/.local/state"))
        .join("elamness")
}

impl Daemon {
    /// The same lookup as `elam`: --home, else $ELAMNESS_HOME, else
    /// $XDG_STATE_HOME/elamness (~/.local/state/elamness), or
    /// %LOCALAPPDATA%\elamness on Windows; the port from --port, else the one the daemon recorded, else 7421.
    fn discover() -> Daemon {
        let home = argument("--home")
            .or_else(|| std::env::var("ELAMNESS_HOME").ok().filter(|value| !value.is_empty()))
            .map(|value| expand(&value))
            .unwrap_or_else(default_home);
        let recorded = std::fs::read_to_string(home.join("daemon.json"))
            .ok()
            .and_then(|text| serde_json::from_str::<serde_json::Value>(&text).ok())
            .and_then(|value| value["port"].as_u64())
            .and_then(|port| u16::try_from(port).ok());
        let port = argument("--port").and_then(|value| value.parse().ok()).or(recorded);
        Daemon { home, port: port.unwrap_or(DEFAULT_PORT), found: port.is_some() }
    }

    /// The API token, for the daemon and nothing else.
    fn token(&self) -> Option<String> {
        if !self.found {
            return None;
        }
        let token = std::fs::read_to_string(self.home.join("token")).ok()?;
        let token = token.trim().to_string();
        (token.len() >= 32).then_some(token)
    }

    /// Whether it was stopped, for a daemon that no longer answers: one that ends when it is
    /// asked to removes its record, and one that crashed or was killed leaves it.
    fn stopped(&self) -> bool {
        !self.home.join("daemon.json").exists()
    }

    fn base(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }

    fn get(&self, path: &str) -> Result<serde_json::Value, String> {
        if !self.found {
            return Err("Its daemon has not been started yet, or was stopped.".to_string());
        }
        let token = self
            .token()
            .ok_or_else(|| format!("No API token in {} yet.", tilde(&self.home)))?;
        let agent = ureq::AgentBuilder::new()
            .timeout(Duration::from_secs(3))
            .redirects(0)
            .build();
        agent
            .get(&format!("{}{}", self.base(), path))
            .set("Authorization", &format!("Bearer {token}"))
            .call()
            .map_err(|error| match error {
                ureq::Error::Status(401, _) => format!("What answers on port {} is another daemon.", self.port),
                ureq::Error::Status(code, _) => format!("The daemon answered {code}."),
                ureq::Error::Transport(_) => format!("Nothing is answering on port {}.", self.port),
            })?
            .into_json()
            .map_err(|error| error.to_string())
    }

    /// The web screen, with the token in the fragment so it never reaches a log. DESKTOP
    /// makes room for window buttons drawn over the page, which only macOS has.
    fn screen_url(&self, desktop: bool) -> Option<Url> {
        let token = self.token()?;
        let shell = if desktop { "?shell=desktop" } else { "" };
        format!("{}/{shell}#token={token}", self.base()).parse().ok()
    }

    /// The command a person would type to start this daemon.
    fn command(&self) -> String {
        if cfg!(windows) {
            // As options: cmd and PowerShell set a variable in different ways.
            let mut words = vec![match bundled() {
                Some(folder) => format!("\"{}\"", folder.join("elam.cmd").display()),
                None => "elam".to_string(),
            }];
            if self.home != default_home() {
                words.push(format!("--home \"{}\"", self.home.display()));
            }
            if self.port != DEFAULT_PORT {
                words.push(format!("--port {}", self.port));
            }
            words.push("daemon".to_string());
            return words.join(" ");
        }
        let mut words = Vec::new();
        if self.home != default_home() {
            words.push(format!("ELAMNESS_HOME={}", tilde(&self.home)));
        }
        words.push("elam".to_string());
        if self.port != DEFAULT_PORT {
            words.push(format!("--port {}", self.port));
        }
        words.push("daemon".to_string());
        words.join(" ")
    }
}

struct Shared {
    status_item: Mutex<Option<MenuItem<tauri::Wry>>>,
}

// ------------------------------------------------------- the start page's calls

#[derive(Serialize)]
struct Connection {
    connected: bool,
    home: String,
    port: u16,
    reason: String,
    command: String,
    /// The daemon was named with --home or --port, so someone else starts it.
    managed: bool,
    /// The app brought the daemon with it, so opening the app is asking for it.
    bundled: bool,
}

fn managed() -> bool {
    argument("--home").is_some() || argument("--port").is_some()
}

/// Look for the daemon; when it answers, show its web screen in the window.
#[tauri::command]
fn connect(app: AppHandle) -> Connection {
    let daemon = Daemon::discover();
    let (connected, reason) = match daemon.get("/v1/health") {
        Ok(_) => (true, String::new()),
        Err(reason) => (false, reason),
    };
    if connected {
        if let (Some(url), Some(window)) = (daemon.screen_url(cfg!(target_os = "macos")), app.get_webview_window("main")) {
            let _ = window.navigate(url);
        }
    }
    Connection {
        connected,
        home: tilde(&daemon.home),
        port: daemon.port,
        reason,
        command: daemon.command(),
        managed: managed(),
        bundled: bundled().is_some(),
    }
}

/// Where the output of a daemon started here goes.
fn log_folder() -> PathBuf {
    if cfg!(target_os = "macos") {
        expand("~/Library/Logs/Elamness")
    } else if cfg!(windows) {
        named_folder("LOCALAPPDATA").unwrap_or_else(home_dir).join("Elamness Logs")
    } else {
        named_folder("XDG_CACHE_HOME").unwrap_or_else(|| expand("~/.cache")).join("elamness")
    }
}

/// `elam daemon`, from a login shell so that it finds elam, git and the agents the
/// way a terminal would.
#[cfg(unix)]
fn daemon_command(port: u16) -> Command {
    use std::os::unix::process::CommandExt;
    let mac = cfg!(target_os = "macos");
    let shell = std::env::var("SHELL")
        .unwrap_or_else(|_| if mac { "/bin/zsh" } else { "/bin/sh" }.to_string());
    // Outside macOS the folder is named: an app is started in one that nobody chose.
    let folder = if mac { "" } else { " --allow-root \"$HOME\"" };
    let mut command = Command::new(shell);
    command
        .args(["-l", "-i", "-c", &format!("exec elam --port {port} daemon{folder}")])
        .process_group(0);
    command
}

/// `elam daemon`: the one the installer brought, else an installed one. An app has the PATH
/// a terminal has, but the folder that `uv tool install` puts elam in may not be on it yet.
#[cfg(windows)]
fn daemon_command(port: u16) -> Command {
    use std::os::windows::process::CommandExt;
    const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let installed = home_dir().join(".local").join("bin").join("elam.exe");
    let mut command = match bundled() {
        Some(folder) => {
            let mut python = Command::new(folder.join("runtime").join("python.exe"));
            python.args(["-I", "-m", "elamness"]);
            python
        }
        None if installed.is_file() => Command::new(installed),
        None => Command::new("elam"),
    };
    command
        .current_dir(home_dir())
        .args(["--port", &port.to_string(), "daemon", "--allow-root"])
        .arg(home_dir())
        .creation_flags(CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW);
    command
}

/// Start the daemon in the background. It keeps running when the app quits.
#[tauri::command]
fn start_daemon() -> Result<(), String> {
    if managed() {
        // Its folders, port and PATH were chosen where it was started; a daemon
        // started here would not have them.
        return Err("This window follows a daemon started in a terminal. Start it there again.".to_string());
    }
    let daemon = Daemon::discover();
    let logs = log_folder();
    std::fs::create_dir_all(&logs).map_err(|error| error.to_string())?;
    let log = std::fs::File::create(logs.join("daemon.log")).map_err(|error| error.to_string())?;
    let mut command = daemon_command(daemon.port);
    command
        .env("ELAMNESS_HOME", &daemon.home)
        .stdin(Stdio::null())
        .stdout(log.try_clone().map_err(|error| error.to_string())?)
        .stderr(log);
    command
        .spawn()
        .map(|_| ())
        .map_err(|error| format!("Could not start elam: {error}"))
}

// ---------------------------------------------------------------- the window

/// The start page. It is told when the daemon was STOPPED on purpose, so that it does not
/// start it again by itself.
fn start_page(stopped: bool) -> Url {
    #[cfg(windows)]
    let url = "http://tauri.localhost/index.html";
    #[cfg(not(windows))]
    let url = "tauri://localhost/index.html";
    let mut url: Url = url.parse().expect("a valid start page address");
    if stopped {
        url.set_fragment(Some("stopped"));
    }
    url
}

fn open_window(app: &AppHandle) -> tauri::Result<()> {
    let builder = WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
        .title("Elamness")
        .inner_size(1180.0, 780.0)
        .min_inner_size(720.0, 480.0)
        .incognito(true);
    #[cfg(target_os = "macos")]
    let builder = builder
        .title_bar_style(tauri::TitleBarStyle::Overlay)
        .hidden_title(true);
    builder.build()?;
    Ok(())
}

fn show_main(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

/// The port of the daemon whose web screen the window shows, if it shows one.
fn screen_port(app: &AppHandle) -> Option<u16> {
    let url = app.get_webview_window("main")?.url().ok()?;
    (url.host_str() == Some("127.0.0.1")).then(|| url.port_or_known_default()).flatten()
}

fn show_start_page(app: &AppHandle, stopped: bool) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.navigate(start_page(stopped));
    }
}

fn reload(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.eval("location.reload()");
    }
}

fn open_in_browser(app: &AppHandle) {
    if let Some(url) = Daemon::discover().screen_url(false) {
        let _ = app.opener().open_url(url.as_str(), None::<&str>);
    }
}

/// What the app holds of other people's work, with the terms of each part.
fn licences(app: &AppHandle) -> Option<PathBuf> {
    let file = app.path().resource_dir().ok()?.join("THIRD-PARTY.txt");
    file.is_file().then_some(file)
}

fn open_licences(app: &AppHandle) {
    if let Some(file) = licences(app) {
        let _ = app.opener().open_path(file.display().to_string(), None::<&str>);
    }
}

// ------------------------------------------------------- menu bar and the Dock

fn build_menu(app: &AppHandle) -> tauri::Result<()> {
    let reload_item = MenuItemBuilder::with_id("reload", "Reload")
        .accelerator("CmdOrCtrl+R")
        .build(app)?;
    let browser_item = MenuItemBuilder::with_id("browser", "Open in Browser")
        .accelerator("CmdOrCtrl+Shift+O")
        .build(app)?;
    let licences_item = MenuItemBuilder::with_id("licences", "Licences").build(app)?;
    // macOS fills this box from the app itself. Elsewhere it would not open without a word.
    let about = (!cfg!(target_os = "macos")).then(|| AboutMetadata {
        name: Some("Elamness".to_string()),
        version: Some(app.package_info().version.to_string()),
        license: Some("Elamness License 1.0".to_string()),
        copyright: Some("Copyright 2026 Siddhant Rajhans".to_string()),
        ..Default::default()
    });
    let app_menu = SubmenuBuilder::new(app, "Elamness")
        .about(about)
        .item(&licences_item)
        .separator()
        .services()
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
    let view = SubmenuBuilder::new(app, "View")
        .item(&reload_item)
        .item(&browser_item)
        .separator()
        .fullscreen()
        .build()?;
    let window = SubmenuBuilder::new(app, "Window")
        .minimize()
        .maximize()
        .separator()
        .close_window()
        .build()?;
    let menu = MenuBuilder::new(app)
        .items(&[&app_menu, &edit, &view, &window])
        .build()?;
    app.set_menu(menu)?;
    Ok(())
}

fn build_tray(app: &AppHandle) -> tauri::Result<MenuItem<tauri::Wry>> {
    let status = MenuItemBuilder::with_id("status", "Connecting…")
        .enabled(false)
        .build(app)?;
    let open = MenuItemBuilder::with_id("open", "Open Elamness").build(app)?;
    let browser = MenuItemBuilder::with_id("browser", "Open in Browser").build(app)?;
    let quit = MenuItemBuilder::with_id("quit", "Quit Elamness").build(app)?;
    let menu = MenuBuilder::new(app)
        .item(&status)
        .separator()
        .item(&open)
        .item(&browser)
        .separator()
        .item(&quit)
        .build()?;
    // macOS colours a black drawing to suit its menu bar; elsewhere it could be black on black.
    #[cfg(target_os = "macos")]
    let icon = tauri::image::Image::from_bytes(include_bytes!("../icons/tray.png"))?;
    #[cfg(not(target_os = "macos"))]
    let icon = tauri::image::Image::from_bytes(include_bytes!("../icons/32x32.png"))?;
    TrayIconBuilder::with_id("main")
        .icon(icon)
        .icon_as_template(cfg!(target_os = "macos"))
        .tooltip("Elamness")
        .menu(&menu)
        .build(app)?;
    Ok(status)
}

fn on_menu(app: &AppHandle, id: &str) {
    match id {
        "open" => show_main(app),
        "browser" => open_in_browser(app),
        "reload" => reload(app),
        "licences" => open_licences(app),
        "quit" => app.exit(0),
        _ => {}
    }
}

/// Show how many items need you, in the menu bar, its menu and on the Dock icon.
/// `None` means the daemon is not answering.
fn show_count(app: &AppHandle, count: Option<usize>) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        let label = match count {
            None => "Elamness isn't running".to_string(),
            Some(0) => "Nothing needs you".to_string(),
            Some(1) => "1 item needs you".to_string(),
            Some(n) => format!("{n} items need you"),
        };
        let shown = count.filter(|n| *n > 0);
        if let Some(item) = handle.state::<Shared>().status_item.lock().unwrap().as_ref() {
            let _ = item.set_text(&label);
        }
        if let Some(tray) = handle.tray_by_id("main") {
            let _ = tray.set_title(shown.map(|n| n.to_string()));
            let _ = tray.set_tooltip(Some(format!("Elamness: {label}")));
        }
        if let Some(window) = handle.get_webview_window("main") {
            let _ = window.set_badge_count(shown.map(|n| n as i64));
        }
    });
}

fn kind_heading(kind: &str) -> &'static str {
    match kind {
        "permission" => "An agent asks for permission",
        "question" => "An agent asks you something",
        "review" => "Work is ready for review",
        "task" => "Attempts are ready to compare",
        "plan" => "A plan needs you",
        _ => "Something needs you",
    }
}

/// A notice says only that something waits. What it is stays in the app, so no
/// command or file name lands in the system's notification history.
fn notify(app: &AppHandle, item: &serde_json::Value) {
    let heading = kind_heading(item["kind"].as_str().unwrap_or(""));
    let _ = app
        .notification()
        .builder()
        .title(heading)
        .body("Open Elamness to see it.")
        .show();
}

/// Every few seconds, read the inbox: update the count, tell about new items,
/// and go back to the start page if the daemon stops answering.
fn watch(app: AppHandle) {
    std::thread::spawn(move || {
        let mut seen: Option<HashSet<String>> = None;
        let mut shown: Option<Option<usize>> = None;
        let mut failures = 0u32;
        loop {
            let daemon = Daemon::discover();
            let count = match daemon.get("/v1/inbox") {
                Ok(value) => {
                    failures = 0;
                    // It was started again on another port than the one the window shows.
                    if screen_port(&app).is_some_and(|port| port != daemon.port) {
                        show_start_page(&app, false);
                    }
                    let items = value["items"].as_array().cloned().unwrap_or_default();
                    let ids: HashSet<String> = items
                        .iter()
                        .filter_map(|item| item["id"].as_str().map(str::to_owned))
                        .collect();
                    if let Some(previous) = &seen {
                        for item in &items {
                            if item["id"].as_str().is_some_and(|id| !previous.contains(id)) {
                                notify(&app, item);
                            }
                        }
                    }
                    seen = Some(ids);
                    Some(items.len())
                }
                Err(_) => {
                    failures += 1;
                    if failures == FAILURES_BEFORE_START_PAGE && screen_port(&app).is_some() {
                        show_start_page(&app, daemon.stopped());
                    }
                    None
                }
            };
            if shown != Some(count) {
                show_count(&app, count);
                shown = Some(count);
            }
            std::thread::sleep(POLL);
        }
    });
}

// ---------------------------------------------------------------- self-check

/// What the web screen shows, written into the address's fragment, where the app
/// can read it back.
const SELF_CHECK_PAGE: &str = r##"(() => {
  const q = (s) => document.querySelector(s);
  const all = (s) => [...document.querySelectorAll(s)];
  const box = (n) => {
    if (!n) return null;
    const r = n.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)];
  };
  const ring = q('.ring');
  const report = {
    title: document.title,
    desktop: document.documentElement.classList.contains('desktop'),
    viewport: [innerWidth, innerHeight],
    visibility: document.visibilityState,
    tabsShown: !!q('#tabs') && !q('#tabs').hidden,
    heading: q('main h1') ? q('main h1').textContent : null,
    cards: all('article.card').length,
    buttons: all('article.card .buttons button').map((b) => b.textContent).slice(0, 6),
    top: box(q('.topbar')),
    strip: box(q('#strip')),
    stripText: q('#strip') ? q('#strip').innerText.replace(/\s+/g, ' ').slice(0, 200) : null,
    rings: all('.ring').length,
    ringPaint: ring ? getComputedStyle(ring).backgroundImage.slice(0, 70) : null,
    supports: {
      oklch: CSS.supports('color', 'oklch(0.5 0.1 268)'),
      conic: CSS.supports('background-image', 'conic-gradient(red 10%, blue 0)'),
      colorMix: CSS.supports('color', 'color-mix(in oklch, red 50%, blue)'),
    },
    error: q('main .error') ? q('main .error').textContent : null,
  };
  location.hash = 'selfcheck=' + encodeURIComponent(JSON.stringify(report));
})();"##;

/// A click on a tab, and what the page shows after it.
const SELF_CHECK_CLICK: &str = r##"(() => {
  const tab = document.getElementById('tab-sessions');
  if (tab) tab.click();
  setTimeout(() => {
    const h = document.querySelector('main h1');
    location.hash = 'selfcheck=' + encodeURIComponent(JSON.stringify({
      heading: h ? h.textContent : null,
      rows: document.querySelectorAll('.rows .row').length,
      current: [...document.querySelectorAll('.tab[aria-current]')].map((t) => t.id),
    }));
  }, 1500);
})();"##;

fn fragment(app: &AppHandle) -> String {
    app.get_webview_window("main")
        .and_then(|window| window.url().ok())
        .and_then(|url| url.fragment().map(str::to_owned))
        .unwrap_or_default()
}

/// With `--self-check FILE` the app checks itself and quits: once the web screen is
/// up it asks the page what it shows, tries the menu bar, Dock and notification
/// calls, and writes the answers to FILE. A build can be checked this way on a Mac
/// nobody is looking at.
fn self_check(app: AppHandle, file: PathBuf) {
    std::thread::spawn(move || {
        let mut report = serde_json::Map::new();
        let mut up = false;
        for _ in 0..60 {
            if screen_port(&app).is_some() {
                up = true;
                break;
            }
            std::thread::sleep(Duration::from_millis(500));
        }
        report.insert("web_screen_up".into(), up.into());
        std::thread::sleep(Duration::from_secs(5)); // time to fetch and draw
        if let Some(window) = app.get_webview_window("main") {
            let _ = window.eval(SELF_CHECK_PAGE);
            std::thread::sleep(Duration::from_secs(2));
            report.insert("page".into(), fragment(&app).into());
            let _ = window.eval(SELF_CHECK_CLICK);
            std::thread::sleep(Duration::from_secs(4));
            report.insert("after_click".into(), fragment(&app).into());
        }
        let inbox = Daemon::discover()
            .get("/v1/inbox")
            .map(|value| value["items"].as_array().map_or(0, |items| items.len()) as i64)
            .unwrap_or(-1);
        report.insert("inbox_open".into(), inbox.into());
        report.insert("licences".into(), licences(&app).is_some().into());
        let (sender, receiver) = std::sync::mpsc::channel();
        let handle = app.clone();
        let _ = app.run_on_main_thread(move || {
            let tray = handle
                .tray_by_id("main")
                .map(|tray| format!("{:?}", tray.set_title(Some("7"))))
                .unwrap_or_else(|| "no tray".to_string());
            let badge = handle
                .get_webview_window("main")
                .map(|window| format!("{:?}", window.set_badge_count(Some(7))))
                .unwrap_or_else(|| "no window".to_string());
            let _ = sender.send((tray, badge));
        });
        if let Ok((tray, badge)) = receiver.recv_timeout(Duration::from_secs(5)) {
            report.insert("tray_title".into(), tray.into());
            report.insert("dock_badge".into(), badge.into());
        }
        report.insert(
            "notification_permission".into(),
            format!("{:?}", app.notification().permission_state()).into(),
        );
        let sent = app
            .notification()
            .builder()
            .title("Elamness self-check")
            .body("This notice came from a self-check.")
            .show();
        report.insert("notification_sent".into(), format!("{sent:?}").into());
        let _ = std::fs::write(&file, serde_json::Value::Object(report).to_string());
        std::thread::sleep(Duration::from_millis(500));
        app.exit(0);
    });
}

// ---------------------------------------------------------------------- main

fn main() {
    let builder = tauri::Builder::default();
    // macOS brings an open app forward by itself. Elsewhere, starting it again after its
    // window was closed would open a second one. An app told which daemon to follow is one
    // of its own.
    #[cfg(not(target_os = "macos"))]
    let builder = if managed() {
        builder
    } else {
        builder.plugin(tauri_plugin_single_instance::init(|app, _args, _folder| show_main(app)))
    };
    let app = builder
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        .manage(Shared {
            status_item: Mutex::new(None),
        })
        .invoke_handler(tauri::generate_handler![connect, start_daemon])
        .on_menu_event(|app, event| on_menu(app, event.id().as_ref()))
        .on_window_event(|window, event| {
            // Closing the window keeps the app in the menu bar; Quit ends it.
            if let WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == "main" {
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .setup(|app| {
            let handle = app.handle().clone();
            build_menu(&handle)?;
            let status = build_tray(&handle)?;
            *app.state::<Shared>().status_item.lock().unwrap() = Some(status);
            open_window(&handle)?;
            if let Some(file) = argument("--self-check") {
                self_check(handle.clone(), expand(&file));
            }
            watch(handle);
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("the Elamness app could not start");

    app.run(|app, event| {
        #[cfg(target_os = "macos")]
        if let RunEvent::Reopen { has_visible_windows, .. } = event {
            if !has_visible_windows {
                show_main(app);
            }
        }
        #[cfg(not(target_os = "macos"))]
        let _ = (app, event);
    });
}
