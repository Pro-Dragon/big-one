//! Daemon path discovery, Named Pipe naming, detached launch, and PID watching.

use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

/// Windows process creation flags so launching the daemon opens no console window
/// and lets it keep running after the GUI closes.
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
#[cfg(windows)]
const DETACHED_PROCESS: u32 = 0x0000_0008;
#[cfg(windows)]
const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;

/// Return true when `project_root` is a packaged `engine/` sidecar bundle.
pub fn is_packaged_root(project_root: &Path) -> bool {
    project_root.join(".bigone_packaged").is_file()
}

/// Find the Big-one runtime root (packaged `<exe_dir>/engine` or dev repo root).
pub fn find_project_root() -> PathBuf {
    if let Ok(explicit) = std::env::var("BIGONE_PROJECT_ROOT") {
        let p = PathBuf::from(explicit);
        if p.exists() {
            return p;
        }
    }

    // Prefer packaged sidecar bundled directly beside `big-one-ui.exe`.
    if let Some(exe_dir) = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf))
    {
        let sidecar = exe_dir.join("engine");
        if sidecar.join(".bigone_packaged").is_file()
            && sidecar.join("app").join("monitoring").join("control_pipe.py").is_file()
        {
            return sidecar;
        }
    }

    // Dev mode: walk up from cwd or exe path until we find `app/monitoring`.
    let starts = [
        std::env::current_dir().ok(),
        std::env::current_exe().ok().and_then(|p| p.parent().map(Path::to_path_buf)),
    ];
    for start in starts.into_iter().flatten() {
        for ancestor in start.ancestors() {
            if ancestor.join("app").join("monitoring").join("control_pipe.py").is_file() {
                return ancestor.to_path_buf();
            }
        }
    }

    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

/// Resolve the writable SQLite DB path (packaged -> `%LOCALAPPDATA%\Big-one\search.db`).
pub fn resolve_db_path(project_root: &Path) -> PathBuf {
    if let Ok(explicit) = std::env::var("BIGONE_DB_PATH") {
        if !explicit.trim().is_empty() {
            return PathBuf::from(explicit);
        }
    }
    if let Ok(data_dir) = std::env::var("BIGONE_DATA_DIR") {
        if !data_dir.trim().is_empty() {
            return PathBuf::from(data_dir).join("search.db");
        }
    }
    if is_packaged_root(project_root) {
        if let Ok(local_app_data) = std::env::var("LOCALAPPDATA") {
            if !local_app_data.trim().is_empty() {
                return PathBuf::from(local_app_data).join("Big-one").join("search.db");
            }
        }
    }
    project_root.join("search.db")
}

/// Strip Windows verbatim prefixes properly (preserving UNC `\\server\share\...`).
fn strip_verbatim(text: &str) -> String {
    let s = text.replace('/', "\\");
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{rest}")
    } else if let Some(rest) = s.strip_prefix(r"\\?\") {
        rest.to_string()
    } else {
        s
    }
}

/// Lexically collapse `.`, `..`, and duplicate `\` without requiring the path to exist.
fn lexical_normalize_windows(raw: &Path) -> PathBuf {
    use std::path::Component;
    let abs = if raw.is_absolute() {
        raw.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("."))
            .join(raw)
    };
    let mut out = PathBuf::new();
    for comp in abs.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

/// Normalize a Windows path the same way Python's `os.path.normcase(os.path.normpath(...))`
/// does (matching `resolve(strict=False)`), so both processes compute the exact same pipe name.
pub fn canonical_db_key(db_path: &Path) -> String {
    let resolved = if let Ok(canon) = std::fs::canonicalize(db_path) {
        canon
    } else {
        let abs = lexical_normalize_windows(db_path);
        // Canonicalize the deepest existing ancestor to match Python's `resolve(strict=False)`.
        let mut tail: Vec<std::ffi::OsString> = Vec::new();
        let mut cursor = abs.as_path();
        let mut base: Option<PathBuf> = None;
        loop {
            if cursor.exists() {
                if let Ok(canon) = std::fs::canonicalize(cursor) {
                    base = Some(canon);
                    break;
                }
            }
            match (cursor.file_name(), cursor.parent()) {
                (Some(name), Some(parent)) => {
                    tail.push(name.to_os_string());
                    cursor = parent;
                }
                _ => break,
            }
        }
        if let Some(mut path) = base {
            for part in tail.into_iter().rev() {
                path.push(part);
            }
            path
        } else {
            abs
        }
    };

    let mut text = strip_verbatim(&resolved.to_string_lossy());

    // Trim trailing backslash unless it is a drive root like `C:\`.
    while text.len() > 3 && text.ends_with('\\') {
        text.pop();
    }

    text.to_lowercase()
}

/// Return `\\.\pipe\BigOneControl-<first 16 hex chars of SHA-256>`.
/// Matches `app/monitoring/control_pipe.py::control_pipe_name()` byte-for-byte.
pub fn pipe_name_for_db(db_path: &Path) -> String {
    let key = canonical_db_key(db_path);
    let digest = Sha256::digest(key.as_bytes());
    let mut hex16 = String::with_capacity(16);
    for byte in &digest[..8] {
        use std::fmt::Write;
        let _ = write!(&mut hex16, "{byte:02x}");
    }
    format!(r"\\.\pipe\BigOneControl-{hex16}")
}

/// Find bundled embeddable `pythonw.exe` (packaged) or `.venv\Scripts\pythonw.exe` (dev).
pub fn resolve_python(project_root: &Path) -> PathBuf {
    for name in ["pythonw.exe", "python.exe"] {
        let bundled = project_root.join(name);
        if bundled.is_file() {
            return bundled;
        }
    }
    let scripts = project_root.join(".venv").join("Scripts");
    for name in ["pythonw.exe", "python.exe"] {
        let candidate = scripts.join(name);
        if candidate.is_file() {
            return candidate;
        }
    }
    PathBuf::from("python")
}

/// Spawn the headless Big-one Python daemon detached so it outlives the GUI.
/// Returns the spawned `Child` handle so the caller can detect immediate startup crashes.
pub fn spawn_detached_daemon(
    project_root: &Path,
    db_path: &Path,
) -> Result<std::process::Child, String> {
    let python = resolve_python(project_root);
    let mut cmd = Command::new(python);
    cmd.current_dir(project_root)
        .args(["-m", "app.monitoring"]);

    if is_packaged_root(project_root) {
        cmd.env("BIGONE_PACKAGED", "1");
    }

    let default_db = project_root.join("search.db");
    if canonical_db_key(db_path) != canonical_db_key(&default_db) {
        cmd.arg("--db").arg(db_path);
    }
    if let Ok(lance_dir) = std::env::var("BIGONE_LANCEDB_DIR") {
        if !lance_dir.trim().is_empty() {
            cmd.arg("--lancedb").arg(lance_dir);
        }
    }
    if let Ok(root_dir) = std::env::var("BIGONE_ROOT_DIR") {
        if !root_dir.trim().is_empty() {
            cmd.arg("--root").arg(root_dir);
        }
    }
    cmd.arg("run")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());

    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP);

    cmd.spawn()
        .map_err(|err| format!("Failed to start Big-one daemon: {err}"))
}

/// Wait on a Windows process handle using 0% CPU and invoke `on_exit` the instant
/// the daemon process terminates (even if killed in Task Manager).
///
/// This is the ONLY `unsafe` block in the entire Tauri app!
#[cfg(windows)]
pub fn watch_daemon_exit<F>(daemon_pid: u32, on_exit: F)
where
    F: FnOnce() + Send + 'static,
{
    use windows_sys::Win32::Foundation::{CloseHandle, WAIT_OBJECT_0};
    use windows_sys::Win32::System::Threading::{
        OpenProcess, WaitForSingleObject, INFINITE, PROCESS_SYNCHRONIZE,
    };

    std::thread::Builder::new()
        .name("bigone-pid-watcher".into())
        .spawn(move || unsafe {
            let handle = OpenProcess(PROCESS_SYNCHRONIZE, 0, daemon_pid);
            if handle.is_null() {
                return;
            }
            let result = WaitForSingleObject(handle, INFINITE);
            CloseHandle(handle);
            if result == WAIT_OBJECT_0 {
                on_exit();
            }
        })
        .ok();
}

#[cfg(not(windows))]
pub fn watch_daemon_exit<F>(_daemon_pid: u32, _on_exit: F)
where
    F: FnOnce() + Send + 'static,
{
}

