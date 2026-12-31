//! Safe local OS actions requested by the React frontend.
//!
//! Never trust raw paths from JavaScript directly:
//! - Opening a file requires an allowed document extension (`.pdf/.docx/.txt/.md`)
//!   AND the path must live inside `selected_root` or `failed_files`.
//! - Revealing in Explorer requires membership in `selected_root` or `failed_files`.

use serde_json::Value;
use std::path::{Path, PathBuf};
use std::process::Command;

#[cfg(windows)]
use std::os::windows::process::CommandExt;

const ALLOWED_EXTENSIONS: &[&str] = &["pdf", "docx", "txt", "md"];
const TASK_NAME: &str = "BigOneUserMonitor";
const RUN_KEY: &str = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run";
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

fn strip_verbatim(path_str: &str) -> String {
    let s = path_str.replace('/', "\\");
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{rest}")
    } else if let Some(rest) = s.strip_prefix(r"\\?\") {
        rest.to_string()
    } else {
        s
    }
}

fn normalize_cmp(path: &Path) -> String {
    let mut s = strip_verbatim(&path.to_string_lossy()).to_lowercase();
    while s.len() > 3 && s.ends_with('\\') {
        s.pop();
    }
    s
}

/// Resolve `.`, `..`, symlinks, and junctions on disk so prefix checks cannot be bypassed.
/// When `allow_missing_leaf` is true, falls back to canonicalizing the parent folder
/// (useful for revealing a failed/deleted file while still rejecting `..` escapes).
fn canonicalize_for_check(raw_path: &str, allow_missing_leaf: bool) -> Option<String> {
    let trimmed = raw_path.trim();
    if trimmed.is_empty() {
        return None;
    }
    let path = Path::new(trimmed);
    if let Ok(resolved) = std::fs::canonicalize(path) {
        return Some(normalize_cmp(&resolved));
    }
    if !allow_missing_leaf {
        return None;
    }
    let parent = path.parent()?;
    let leaf = path.file_name()?;
    let leaf_str = leaf.to_string_lossy();
    if leaf_str == "." || leaf_str == ".." {
        return None;
    }
    let resolved_parent = std::fs::canonicalize(parent).ok()?;
    Some(normalize_cmp(&resolved_parent.join(leaf)))
}

/// Check that `target` resolves inside `selected_root` (with segment boundary!)
/// or matches an explicit entry in `failed_files`.
fn is_known_path(raw_path: &str, status: &Value, allow_missing_leaf: bool) -> bool {
    let Some(target_norm) = canonicalize_for_check(raw_path, allow_missing_leaf) else {
        return false;
    };

    if let Some(root_str) = status.get("selected_root").and_then(Value::as_str) {
        if !root_str.trim().is_empty() {
            if let Some(root_norm) = canonicalize_for_check(root_str, false) {
                let prefix = if root_norm.ends_with('\\') {
                    root_norm.clone()
                } else {
                    format!("{root_norm}\\")
                };
                if target_norm == root_norm || target_norm.starts_with(&prefix) {
                    return true;
                }
            }
        }
    }

    if let Some(failed) = status.get("failed_files").and_then(Value::as_array) {
        for item in failed {
            if let Some(s) = item.as_str() {
                if let Some(failed_norm) = canonicalize_for_check(s, true) {
                    if failed_norm == target_norm {
                        return true;
                    }
                }
            }
        }
    }

    false
}

/// Open an indexed document with its default Windows application.
pub fn open_document(raw_path: &str, status: &Value) -> Result<(), String> {
    let path = PathBuf::from(raw_path);
    if !path.is_file() {
        return Err("File no longer exists on disk.".into());
    }
    if !is_known_path(raw_path, status, false) {
        return Err("Blocked opening a path outside the monitored folder.".into());
    }

    let resolved = std::fs::canonicalize(&path)
        .map_err(|err| format!("Could not resolve file path: {err}"))?;
    let clean = strip_verbatim(&resolved.to_string_lossy());
    let ext = Path::new(&clean)
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.to_lowercase())
        .unwrap_or_default();
    if !ALLOWED_EXTENSIONS.contains(&ext.as_str()) {
        return Err(format!("Blocked opening unsupported file type '.{ext}'."));
    }

    Command::new("explorer.exe")
        .arg(&clean)
        .spawn()
        .map(|_| ())
        .map_err(|err| format!("Could not open file: {err}"))
}

/// Open Windows Explorer with `raw_path` highlighted.
///
/// Uses `raw_arg` on Windows because `Command::arg("/select,C:\\my file.pdf")`
/// wraps the ENTIRE argument in quotes (`"/select,C:\my file.pdf"`), which breaks
/// `explorer.exe`'s parser whenever the folder or filename contains spaces or commas.
/// Explorer requires the quotes around the path only: `/select,"C:\my file.pdf"`.
pub fn reveal_in_explorer(raw_path: &str, status: &Value) -> Result<(), String> {
    if !is_known_path(raw_path, status, true) {
        return Err("Blocked revealing a path outside the monitored folder.".into());
    }
    let clean = strip_verbatim(raw_path).replace('"', "");

    let mut cmd = Command::new("explorer.exe");
    #[cfg(windows)]
    {
        // Avoid trailing `\` before closing quote (e.g. `C:\`) which escapes `"`.
        if clean.len() == 3 && clean.ends_with(":\\") {
            cmd.arg(&clean);
        } else {
            let trimmed = clean.trim_end_matches('\\');
            cmd.raw_arg(format!("/select,\"{trimmed}\""));
        }
    }
    #[cfg(not(windows))]
    cmd.arg(format!("/select,{clean}"));

    cmd.spawn()
        .map(|_| ())
        .map_err(|err| format!("Could not reveal file: {err}"))
}

/// Format stderr (falling back to stdout) from Windows helper commands.
fn format_cmd_error(label: &str, out: &std::process::Output) -> String {
    let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
    if !err.is_empty() {
        return err;
    }
    let stdout = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if !stdout.is_empty() {
        return stdout;
    }
    format!("{label} exited with status {}", out.status)
}

fn query_run_key() -> bool {
    let mut cmd = Command::new("reg.exe");
    cmd.args(["query", RUN_KEY, "/v", TASK_NAME]);
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd.output()
        .map(|out| out.status.success())
        .unwrap_or(false)
}

fn query_legacy_schtask() -> bool {
    let mut cmd = Command::new("schtasks.exe");
    cmd.args(["/Query", "/TN", TASK_NAME]);
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd.output()
        .map(|out| out.status.success())
        .unwrap_or(false)
}

/// Check whether Big-one is enabled to start at Windows logon.
/// Checks the standard-user `HKCU\...\Run` key first (no admin rights required),
/// and falls back to legacy Task Scheduler `BigOneUserMonitor` if installed earlier.
pub fn query_logon_task() -> bool {
    query_run_key() || query_legacy_schtask()
}

/// Enable or disable per-user Windows logon startup without requiring Administrator rights.
///
/// Windows 11 rejects `schtasks.exe /Create /SC ONLOGON` for non-elevated users with
/// `ERROR: Access is denied.`. Writing under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
/// works cleanly for standard users and appears in Task Manager -> Startup apps.
pub fn set_logon_task(project_root: &Path, enabled: bool) -> Result<(), String> {
    if !enabled {
        if query_run_key() {
            let mut cmd = Command::new("reg.exe");
            cmd.args(["delete", RUN_KEY, "/v", TASK_NAME, "/f"]);
            #[cfg(windows)]
            cmd.creation_flags(CREATE_NO_WINDOW);
            let out = cmd
                .output()
                .map_err(|err| format!("reg.exe failed: {err}"))?;
            if !out.status.success() {
                return Err(format_cmd_error("reg.exe", &out));
            }
        }
        // Also remove a legacy Task Scheduler entry if one was created previously.
        if query_legacy_schtask() {
            let mut cmd = Command::new("schtasks.exe");
            cmd.args(["/Delete", "/TN", TASK_NAME, "/F"]);
            #[cfg(windows)]
            cmd.creation_flags(CREATE_NO_WINDOW);
            let out = cmd
                .output()
                .map_err(|err| format!("schtasks failed: {err}"))?;
            if !out.status.success() {
                return Err(format_cmd_error("schtasks", &out));
            }
        }
        return Ok(());
    }

    let scripts = project_root.join(".venv").join("Scripts");
    let py = ["pythonw.exe", "python.exe"]
        .iter()
        .map(|n| scripts.join(n))
        .find(|p| p.is_file())
        .unwrap_or_else(|| PathBuf::from("python"));
    let script = project_root.join("app").join("monitoring").join("background.py");
    let task_run = format!("\"{}\" \"{}\" run", py.display(), script.display());

    let mut cmd = Command::new("reg.exe");
    cmd.args([
        "add", RUN_KEY, "/v", TASK_NAME, "/t", "REG_SZ", "/d", &task_run, "/f",
    ]);
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    let out = cmd
        .output()
        .map_err(|err| format!("reg.exe failed: {err}"))?;

    if !out.status.success() {
        return Err(format_cmd_error("reg.exe", &out));
    }
    Ok(())
}

