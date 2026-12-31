//! Simple Windows Named Pipe JSON-lines client.
//!
//! Rust's standard library can open a Windows Named Pipe (`\\.\pipe\...`)
//! just like a regular file — no `unsafe` code needed!

use serde_json::{Map, Value};
use std::fs::{File, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

/// Holds the active pipe reader and writer halves for one channel.
struct PipeConnection {
    reader: BufReader<File>,
    writer: File,
}

impl PipeConnection {
    /// Open the pipe once. On Windows, `ERROR_PIPE_BUSY` simply means retry briefly.
    fn open(pipe_name: &str) -> Result<Self, String> {
        let writer = OpenOptions::new()
            .read(true)
            .write(true)
            .open(pipe_name)
            .map_err(|err| format!("Could not open pipe '{pipe_name}': {err}"))?;

        // Duplicate the handle so reading and writing can live in separate wrappers.
        let reader_file = writer
            .try_clone()
            .map_err(|err| format!("Could not clone pipe handle: {err}"))?;

        Ok(Self {
            reader: BufReader::new(reader_file),
            writer,
        })
    }

    /// Send one JSON object terminated by '\n', then read one JSON object reply.
    fn round_trip(&mut self, request: &Value) -> Result<Value, String> {
        let line = serde_json::to_string(request)
            .map_err(|err| format!("Failed to encode JSON request: {err}"))?;

        writeln!(self.writer, "{line}")
            .and_then(|_| self.writer.flush())
            .map_err(|err| format!("PIPE_DISCONNECTED: {err}"))?;

        let mut reply = String::new();
        let bytes = self
            .reader
            .read_line(&mut reply)
            .map_err(|err| format!("PIPE_DISCONNECTED: {err}"))?;

        if bytes == 0 {
            return Err("PIPE_DISCONNECTED: Daemon closed the pipe.".into());
        }

        serde_json::from_str(&reply)
            .map_err(|err| format!("Invalid JSON reply from daemon: {err}"))
    }
}

/// Thread-safe client wrapping a single Named Pipe channel.
///
/// We create TWO `PipeClient` instances inside `AppState`:
/// - `status_pipe` for fast polling (`status`, `root_show`, `failed_list`, `journal_history`)
/// - `action_pipe` for slower calls (`search`, `setup`, `recover_root`, `reconcile`)
/// That way, fast status checks never wait behind a slow search query.
pub struct PipeClient {
    pipe_name: String,
    conn: Mutex<Option<PipeConnection>>,
    next_id: AtomicU64,
}

impl PipeClient {
    pub fn new(pipe_name: String) -> Self {
        Self {
            pipe_name,
            conn: Mutex::new(None),
            next_id: AtomicU64::new(1),
        }
    }

    /// Keep trying to connect until `timeout` expires.
    pub fn connect(&self, timeout: Duration) -> Result<(), String> {
        let deadline = Instant::now() + timeout;
        loop {
            match PipeConnection::open(&self.pipe_name) {
                Ok(new_conn) => {
                    let mut guard = self.conn.lock().map_err(|_| "Pipe lock poisoned")?;
                    *guard = Some(new_conn);
                    return Ok(());
                }
                Err(err) => {
                    if Instant::now() >= deadline {
                        return Err(err);
                    }
                    std::thread::sleep(Duration::from_millis(75));
                }
            }
        }
    }

    /// Drop the open pipe handle without stopping the daemon process.
    pub fn disconnect(&self) {
        if let Ok(mut guard) = self.conn.lock() {
            *guard = None;
        }
    }

    /// Send an RPC operation like `request("search", json!({ "query": "hi", "limit": 5 }))`.
    pub fn request(&self, op: &str, params: Map<String, Value>) -> Result<Value, String> {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let mut payload = Map::new();
        payload.insert("id".into(), Value::from(id));
        payload.insert("op".into(), Value::from(op));
        for (k, v) in params {
            payload.insert(k, v);
        }

        let mut guard = self.conn.lock().map_err(|_| "Pipe lock poisoned")?;
        let conn = guard
            .as_mut()
            .ok_or_else(|| "PIPE_DISCONNECTED: Not connected to daemon.".to_string())?;

        match conn.round_trip(&Value::Object(payload)) {
            Ok(val) => Ok(val),
            Err(err) => {
                // Clear broken handle so the caller knows we are disconnected.
                if err.starts_with("PIPE_DISCONNECTED") {
                    *guard = None;
                }
                Err(err)
            }
        }
    }
}

