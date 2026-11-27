//! Shared helpers.

use std::time::Duration;

use tokio::sync::watch;

/// Sleep in 1s chunks so shutdown is honored promptly.
pub async fn sleep_chunked(seconds: f64, running: &watch::Receiver<bool>) {
    let whole = seconds.floor() as u64;
    for _ in 0..whole {
        if !*running.borrow() {
            break;
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    let frac = seconds - whole as f64;
    if frac > 0.0 && *running.borrow() {
        tokio::time::sleep(Duration::from_secs_f64(frac)).await;
    }
}

pub fn env_f64(key: &str, default: f64) -> f64 {
    std::env::var(key)
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(default)
}

pub fn env_u32(key: &str, default: u32) -> u32 {
    std::env::var(key)
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(default)
}

pub fn env_usize(key: &str, default: usize) -> usize {
    std::env::var(key)
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(default)
}

pub fn env_string(key: &str, default: &str) -> String {
    std::env::var(key).unwrap_or_else(|_| default.to_string())
}
