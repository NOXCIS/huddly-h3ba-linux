//! Shared RTSP session ownership and reconnect pacing for H3BA tools.
//!
//! The camera allows exactly one RTSP session and punishes rapid reconnects.
//! All tools must coordinate through the flock lease and shared cooldown state.

use std::fs::{File, OpenOptions};
use std::io::Write;
use std::os::fd::AsRawFd;
use std::path::PathBuf;
use std::process::Command;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{bail, Context, Result};
use nix::fcntl::{flock, FlockArg};
use serde::{Deserialize, Serialize};

static RUN_DIR_OVERRIDE: Mutex<Option<PathBuf>> = Mutex::new(None);

#[cfg(test)]
pub fn set_run_dir_for_tests(path: PathBuf) {
    *RUN_DIR_OVERRIDE.lock().unwrap() = Some(path);
}

#[cfg(test)]
pub fn clear_run_dir_for_tests() {
    *RUN_DIR_OVERRIDE.lock().unwrap() = None;
}

pub fn run_dir() -> PathBuf {
    RUN_DIR_OVERRIDE
        .lock()
        .unwrap()
        .clone()
        .unwrap_or_else(|| PathBuf::from("/run/huddly-h3ba"))
}

fn lock_path() -> PathBuf {
    run_dir().join("rtsp.lock")
}

fn state_path() -> PathBuf {
    run_dir().join("session.json")
}

pub fn ensure_run_dir() -> Result<()> {
    std::fs::create_dir_all(run_dir()).context("create run dir")
}

/// How long to wait before opening the next RTSP session.
///
/// Escalate hard (30s -> 120s -> 480s -> 600s cap) until a session sticks;
/// a healthy run (>= 45s of data) resets to immediate retries.
pub fn next_reconnect_delay(data_lifetime: f64, current: f64) -> f64 {
    if data_lifetime >= 45.0 {
        return 0.0;
    }
    if data_lifetime < 10.0 {
        return (current * 4.0).max(30.0).min(600.0);
    }
    (current + 30.0).min(600.0)
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SessionState {
    pub backoff: f64,
    pub last_end: f64,
}

impl Default for SessionState {
    fn default() -> Self {
        Self {
            backoff: 0.0,
            last_end: 0.0,
        }
    }
}

pub fn load_state() -> SessionState {
    let _ = ensure_run_dir();
    match std::fs::read_to_string(state_path()) {
        Ok(text) => serde_json::from_str(&text).unwrap_or_default(),
        Err(_) => SessionState::default(),
    }
}

pub fn save_state(backoff: f64, last_end: Option<f64>) -> Result<()> {
    ensure_run_dir()?;
    let mut state = load_state();
    state.backoff = backoff;
    if let Some(t) = last_end {
        state.last_end = t;
    }
    let text = serde_json::to_string(&state)?;
    std::fs::write(state_path(), text).context("write session.json")?;
    Ok(())
}

fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// Update shared cooldown after a session ends; return new backoff.
pub fn record_session_end(data_lifetime: f64) -> f64 {
    let state = load_state();
    let backoff = next_reconnect_delay(data_lifetime, state.backoff);
    let _ = save_state(backoff, Some(now_secs()));
    backoff
}

pub fn get_backoff() -> f64 {
    load_state().backoff
}

pub fn reset_cooldown() {
    let _ = save_state(0.0, Some(now_secs()));
}

/// One-shot cleanup of pre-refactor or stray RTSP client processes.
pub fn reap_legacy_relays() {
    let patterns = [
        r"gst-launch-1\.0.*rtspsrc.*v4l2sink",
        r"gst-launch-1\.0.*rtspsrc.*pipewiresink",
        r"gst-launch-1\.0.*rtspsrc.*main-video",
        r"ffmpeg.*rtsp://.*main-video",
    ];
    for pattern in patterns {
        let _ = Command::new("pkill").args(["-f", pattern]).output();
    }
}

/// Exclusive flock lease for the camera's single RTSP session.
pub struct SessionLease {
    blocking: bool,
    file: Option<File>,
    held: bool,
}

impl SessionLease {
    pub fn new(blocking: bool) -> Self {
        Self {
            blocking,
            file: None,
            held: false,
        }
    }

    #[allow(dead_code)]
    pub fn held(&self) -> bool {
        self.held
    }

    pub fn acquire(&mut self) -> Result<bool> {
        ensure_run_dir()?;
        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(false)
            .open(lock_path())
            .context("open rtsp.lock")?;
        let arg = if self.blocking {
            FlockArg::LockExclusive
        } else {
            FlockArg::LockExclusiveNonblock
        };
        match flock(file.as_raw_fd(), arg) {
            Ok(()) => {}
            Err(nix::errno::Errno::EWOULDBLOCK) => {
                return Ok(false);
            }
            Err(e) => return Err(e).context("flock"),
        }
        let mut file = file;
        file.set_len(0)?;
        writeln!(file, "{}", std::process::id())?;
        file.flush()?;
        self.file = Some(file);
        self.held = true;
        Ok(true)
    }

    pub fn release(&mut self) {
        if let Some(file) = self.file.take() {
            let _ = flock(file.as_raw_fd(), FlockArg::Unlock);
            drop(file);
        }
        self.held = false;
    }

    #[allow(dead_code)]
    pub fn acquire_or_err(&mut self) -> Result<()> {
        if !self.acquire()? {
            bail!("another process holds the RTSP session lease");
        }
        Ok(())
    }
}

impl Drop for SessionLease {
    fn drop(&mut self) {
        self.release();
    }
}

pub fn format_path() -> PathBuf {
    run_dir().join("loopback-format")
}

pub fn load_advertised_format() -> String {
    std::fs::read_to_string(format_path())
        .map(|s| s.trim().to_string())
        .unwrap_or_default()
}

pub fn save_advertised_format(fmt: &str) {
    let _ = ensure_run_dir();
    let _ = std::fs::write(format_path(), format!("{fmt}\n"));
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;
    use std::sync::Mutex;
    use tempfile::TempDir;

    // Serialize tests that mutate the process-wide run-dir override.
    static TEST_LOCK: Mutex<()> = Mutex::new(());

    fn with_tmp_run_dir(f: impl FnOnce(&Path)) {
        let _guard = TEST_LOCK.lock().unwrap();
        let tmp = TempDir::new().unwrap();
        set_run_dir_for_tests(tmp.path().to_path_buf());
        f(tmp.path());
        clear_run_dir_for_tests();
    }

    #[test]
    fn healthy_resets() {
        assert_eq!(next_reconnect_delay(45.0, 600.0), 0.0);
        assert_eq!(next_reconnect_delay(120.0, 300.0), 0.0);
    }

    #[test]
    fn doa_escalates_x4_min_30_cap_600() {
        assert_eq!(next_reconnect_delay(3.0, 0.0), 30.0);
        assert_eq!(next_reconnect_delay(5.0, 30.0), 120.0);
        assert_eq!(next_reconnect_delay(1.0, 120.0), 480.0);
        assert_eq!(next_reconnect_delay(0.5, 480.0), 600.0);
        assert_eq!(next_reconnect_delay(2.0, 600.0), 600.0);
    }

    #[test]
    fn mid_range_adds_30() {
        assert_eq!(next_reconnect_delay(15.0, 0.0), 30.0);
        assert_eq!(next_reconnect_delay(20.0, 30.0), 60.0);
        assert_eq!(next_reconnect_delay(10.0, 570.0), 600.0);
    }

    #[test]
    fn save_load_roundtrip() {
        with_tmp_run_dir(|_| {
            save_state(120.0, Some(12345.0)).unwrap();
            let state = load_state();
            assert_eq!(state.backoff, 120.0);
            assert_eq!(state.last_end, 12345.0);
        });
    }

    #[test]
    fn record_session_end_updates_backoff() {
        with_tmp_run_dir(|_| {
            let backoff = record_session_end(2.0);
            assert_eq!(backoff, 30.0);
            assert_eq!(get_backoff(), 30.0);
            let backoff = record_session_end(1.0);
            assert_eq!(backoff, 120.0);
        });
    }

    #[test]
    fn reset_cooldown_clears() {
        with_tmp_run_dir(|_| {
            save_state(300.0, None).unwrap();
            reset_cooldown();
            assert_eq!(get_backoff(), 0.0);
        });
    }

    #[test]
    fn lease_exclusive() {
        with_tmp_run_dir(|_| {
            let mut a = SessionLease::new(false);
            let mut b = SessionLease::new(false);
            assert!(a.acquire().unwrap());
            assert!(!b.acquire().unwrap());
            a.release();
            assert!(b.acquire().unwrap());
            b.release();
        });
    }
}
