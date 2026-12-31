//! Tauri v2 entry point wiring:
//! - Shared `AppState` with TWO Named Pipe channels (status + actions)
//! - Clean `#[tauri::command]` handlers called from React via `invoke()`
//! - System tray distinguishing "Close Window (Keep Engine Running)" vs "Stop Engine & Quit"
//! - Single-instance window focus + OS-level daemon PID exit watcher

mod actions;
mod daemon;
mod pipe;

use pipe::PipeClient;
use serde_json::{Map, Value};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, State};

/// Shared state managed by Tauri and passed to commands.
struct AppState {
    project_root: PathBuf,
    db_path: PathBuf,
    status_pipe: PipeClient,
    action_pipe: PipeClient,
    connect_lock: Mutex<()>,
    last_status: Mutex<Value>,
    watched_pid: Mutex<Option<u32>>,
    explicit_shutdown: AtomicBool,
}

impl AppState {
    fn new() -> Self {
        let project_root = daemon::find_project_root();
        let db_path = daemon::resolve_db_path(&project_root);
        let pipe_name = daemon::pipe_name_for_db(&db_path);
        Self {
            project_root,
            db_path,
            status_pipe: PipeClient::new(pipe_name.clone()),
            action_pipe: PipeClient::new(pipe_name),
            connect_lock: Mutex::new(()),
            last_status: Mutex::new(Value::Null),
            watched_pid: Mutex::new(None),
            explicit_shutdown: AtomicBool::new(false),
        }
    }

    fn detach_pipes(&self) {
        self.status_pipe.disconnect();
        self.action_pipe.disconnect();
        if let Ok(mut cached) = self.last_status.lock() {
            *cached = Value::Null;
        }
    }

    /// Detach on a background thread so closing the window never blocks the UI thread
    /// waiting on an in-flight synchronous pipe RPC mutex.
    fn detach_pipes_async(self: &Arc<Self>) {
        let st = self.clone();
        std::thread::spawn(move || {
            st.detach_pipes();
        });
    }
}

/// Emit `"daemon-exited"` to React so it can notify briefly and close cleanly.
fn notify_daemon_exit(app: &AppHandle, reason: &str) {
    let state = app.state::<Arc<AppState>>().inner().clone();
    state.detach_pipes_async();
    let final_reason = if state.explicit_shutdown.load(Ordering::SeqCst) {
        "explicit_shutdown"
    } else {
        reason
    };
    let _ = app.emit("daemon-exited", final_reason);
}

/// Stop the Python daemon cleanly using the fast `status_pipe` lane
/// (so shutdown never waits behind a slow search or model load), then exit the GUI.
fn trigger_stop_engine_and_quit(app: AppHandle, st: Arc<AppState>) {
    st.explicit_shutdown.store(true, Ordering::SeqCst);
    let handle = app.clone();
    std::thread::spawn(move || {
        let _ = st.status_pipe.request("shutdown", Map::new());
        st.detach_pipes();
        handle.exit(0);
    });
}

/// Connect to the running daemon (optionally starting it detached if missing).
#[tauri::command]
async fn connect_daemon(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    auto_start: bool,
) -> Result<Value, String> {
    let st = state.inner().clone();
    let app_for_watch = app.clone();

    // Run blocking pipe I/O on a background thread so the UI never freezes.
    tauri::async_runtime::spawn_blocking(move || {
        // Serialize overlapping connect/retry calls and clean up partial handles on error.
        let _guard = st.connect_lock.lock().map_err(|_| "Connect lock poisoned")?;

        // Give an already-running daemon a short window before spawning a new one.
        let quick = st.status_pipe.connect(Duration::from_millis(1200));
        if quick.is_err() {
            if !auto_start {
                return Err("Big-one background engine is not running.".into());
            }
            let mut child = daemon::spawn_detached_daemon(&st.project_root, &st.db_path)?;
            let deadline = Instant::now() + Duration::from_secs(90);
            loop {
                match st.status_pipe.connect(Duration::from_millis(250)) {
                    Ok(()) => break,
                    Err(err) => {
                        if let Ok(Some(exit_status)) = child.try_wait() {
                            st.detach_pipes();
                            return Err(format!(
                                "Big-one daemon exited during startup ({exit_status})."
                            ));
                        }
                        if Instant::now() >= deadline {
                            st.detach_pipes();
                            return Err(err);
                        }
                    }
                }
            }
        }
        if let Err(err) = st.action_pipe.connect(Duration::from_secs(15)) {
            st.detach_pipes();
            return Err(err);
        }

        let hello = match st.status_pipe.request("hello", Map::new()) {
            Ok(val) => val,
            Err(err) => {
                st.detach_pipes();
                return Err(err);
            }
        };
        if hello.get("ok").and_then(Value::as_bool) != Some(true) {
            let msg = hello
                .get("message")
                .or_else(|| hello.get("error"))
                .and_then(Value::as_str)
                .unwrap_or("Daemon rejected handshake.");
            st.detach_pipes();
            return Err(msg.to_string());
        }
        if let Some(pid) = hello.get("daemon_pid").and_then(Value::as_u64) {
            let pid32 = pid as u32;
            let should_watch = {
                let mut current = st.watched_pid.lock().map_err(|_| "Watcher lock poisoned")?;
                if *current == Some(pid32) {
                    false
                } else {
                    *current = Some(pid32);
                    true
                }
            };
            if should_watch {
                let handle = app_for_watch.clone();
                let st_watch = st.clone();
                daemon::watch_daemon_exit(pid32, move || {
                    // Ignore exit events from a superseded daemon PID after reconnect.
                    if st_watch.watched_pid.lock().ok().and_then(|g| *g) == Some(pid32) {
                        notify_daemon_exit(&handle, "process_terminated");
                    }
                });
            }
        }
        Ok(hello)
    })
    .await
    .map_err(|err| format!("Task join error: {err}"))?
}

/// Single clean RPC command for all daemon operations.
/// Fast read-only ops take `status_pipe`; search/mutating ops take `action_pipe`.
#[tauri::command]
async fn daemon_rpc(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
    op: String,
    params: Option<Map<String, Value>>,
) -> Result<Value, String> {
    let st = state.inner().clone();
    let use_status_lane = matches!(
        op.as_str(),
        "hello" | "ping" | "status" | "warmup" | "root_show" | "failed_list" | "journal_history"
    );
    let args = params.unwrap_or_default();

    let result = tauri::async_runtime::spawn_blocking(move || {
        let client = if use_status_lane {
            &st.status_pipe
        } else {
            &st.action_pipe
        };
        let reply = client.request(&op, args)?;
        if op == "status" && reply.get("ok").and_then(Value::as_bool) == Some(true) {
            if let Ok(mut cached) = st.last_status.lock() {
                *cached = reply.clone();
            }
        }
        Ok::<Value, String>(reply)
    })
    .await
    .map_err(|err| format!("Task join error: {err}"))?;

    if let Err(ref err) = result {
        if err.starts_with("PIPE_DISCONNECTED") {
            notify_daemon_exit(&app, "pipe_disconnected");
        }
    }
    result
}

#[tauri::command]
async fn open_file(state: State<'_, Arc<AppState>>, path: String) -> Result<(), String> {
    let cached = state.last_status.lock().map_err(|_| "Lock error")?.clone();
    tauri::async_runtime::spawn_blocking(move || actions::open_document(&path, &cached))
        .await
        .map_err(|err| format!("Task join error: {err}"))?
}

#[tauri::command]
async fn reveal_file(state: State<'_, Arc<AppState>>, path: String) -> Result<(), String> {
    let cached = state.last_status.lock().map_err(|_| "Lock error")?.clone();
    tauri::async_runtime::spawn_blocking(move || actions::reveal_in_explorer(&path, &cached))
        .await
        .map_err(|err| format!("Task join error: {err}"))?
}

#[tauri::command]
async fn get_logon_task_enabled() -> Result<bool, String> {
    // Run `schtasks.exe` off the UI thread so opening Settings never freezes the window.
    tauri::async_runtime::spawn_blocking(actions::query_logon_task)
        .await
        .map_err(|err| format!("Task join error: {err}"))
}

#[tauri::command]
async fn set_logon_task_enabled(
    state: State<'_, Arc<AppState>>,
    enabled: bool,
) -> Result<(), String> {
    let root = state.project_root.clone();
    tauri::async_runtime::spawn_blocking(move || actions::set_logon_task(&root, enabled))
        .await
        .map_err(|err| format!("Task join error: {err}"))?
}

/// Close ONLY the GUI window; the Python daemon stays alive.
#[tauri::command]
fn close_gui_only(app: AppHandle, state: State<'_, Arc<AppState>>) {
    state.inner().detach_pipes_async();
    app.exit(0);
}

/// Explicitly send `shutdown` to the daemon, then close the GUI.
#[tauri::command]
async fn stop_engine_and_quit(
    app: AppHandle,
    state: State<'_, Arc<AppState>>,
) -> Result<(), String> {
    trigger_stop_engine_and_quit(app, state.inner().clone());
    Ok(())
}

fn show_main_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
}

pub fn run() {
    let state = Arc::new(AppState::new());

    tauri::Builder::default()
        .manage(state.clone())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            show_main_window(app);
        }))
        .setup(|app| {
            let open_item = MenuItem::with_id(app, "open", "Open Big-one", true, None::<&str>)?;
            let reconcile_item = MenuItem::with_id(app, "reconcile", "Reconcile Now", true, None::<&str>)?;
            let close_gui_item = MenuItem::with_id(
                app,
                "close_gui",
                "Close Window (Keep Engine Running)",
                true,
                None::<&str>,
            )?;
            let stop_all_item =
                MenuItem::with_id(app, "stop_all", "Stop Engine & Quit", true, None::<&str>)?;

            let menu = Menu::with_items(
                app,
                &[&open_item, &reconcile_item, &close_gui_item, &stop_all_item],
            )?;

            TrayIconBuilder::new()
                .icon(app.default_window_icon().unwrap().clone())
                .menu(&menu)
                .tooltip("Big-one")
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "open" => show_main_window(app),
                    "reconcile" => {
                        let st = app.state::<Arc<AppState>>().inner().clone();
                        let handle = app.clone();
                        std::thread::spawn(move || {
                            let _ = st.action_pipe.request("reconcile", Map::new());
                            let _ = handle.emit("tray-reconcile", ());
                        });
                    }
                    "close_gui" => {
                        app.state::<Arc<AppState>>().inner().detach_pipes_async();
                        app.exit(0);
                    }
                    "stop_all" => {
                        let st = app.state::<Arc<AppState>>().inner().clone();
                        trigger_stop_engine_and_quit(app.clone(), st);
                    }
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        ..
                    } = event
                    {
                        show_main_window(tray.app_handle());
                    }
                })
                .build(app)?;
            Ok(())
        })
        .on_window_event(|window, event| {
            // Closing the window detaches pipes ONLY (never blocks UI thread); daemon keeps running!
            if let tauri::WindowEvent::CloseRequested { .. } = event {
                window
                    .app_handle()
                    .state::<Arc<AppState>>()
                    .inner()
                    .detach_pipes_async();
            }
        })
        .invoke_handler(tauri::generate_handler![
            connect_daemon,
            daemon_rpc,
            open_file,
            reveal_file,
            get_logon_task_enabled,
            set_logon_task_enabled,
            close_gui_only,
            stop_engine_and_quit,
        ])
        .run(tauri::generate_context!())
        .expect("error while running Big-one Tauri app");
}

