//! Huddly H3BA plug-and-play virtual webcam supervisor.
//!
//! Sole RTSP owner: decode once via ffmpeg → HTTP MJPEG :8766, and a separate
//! ffmpeg mirror into v4l2loopback "Huddly L1".

use std::collections::HashSet;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use anyhow::{Context, Result};
use axum::body::Body;
use axum::extract::State as AxumState;
use axum::http::{header, StatusCode};
use axum::response::{Html, IntoResponse, Response};
use axum::routing::get;
use axum::Router;
use bytes::Bytes;
use serde_json::json;
use tokio::sync::watch;
use tracing::{info, warn};

use crate::discover::{discover_camera_ip, ensure_addr, find_h3ba_iface, has_ipv4, iface_host_ip};
use crate::frame::frame_quality;
use crate::session::{
    get_backoff, load_advertised_format, reap_legacy_relays, record_session_end, reset_cooldown,
    save_advertised_format, SessionLease,
};
use crate::stream::resolve_url;
use crate::util::{env_f64, env_string, env_u32, env_usize, sleep_chunked};

const VID: &str = "2bd9";
const PID: &str = "ba5e";
const HOST_ADDR: &str = "169.254.1.1/16";
const HTTP_PORT: u16 = 8766;

const POLL_NO_ADAPTER: f64 = 5.0;
const POLL_DISCOVERY: f64 = 5.0;
const POLL_STREAMING: f64 = 2.0;
const NO_GOOD_TIMEOUT: f64 = 60.0;
const HEALTHY_SESSION_S: f64 = 120.0;
const FPS_LOG_INTERVAL: f64 = 60.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum RelayState {
    WaitAdapter,
    WaitLoopback,
    Cooldown,
    Connecting,
    Streaming,
}

struct FrameReaderInner {
    frame: Option<Bytes>,
    frames: u64,
    raw_frames: u64,
    rejected: u64,
    error: String,
    fps: f64,
    last_frame_at: Option<Instant>,
    dup_streak: u64,
}

struct FrameReader {
    inner: Mutex<FrameReaderInner>,
    cond: Condvar,
}

impl FrameReader {
    fn new() -> Self {
        Self {
            inner: Mutex::new(FrameReaderInner {
                frame: None,
                frames: 0,
                raw_frames: 0,
                rejected: 0,
                error: "starting ffmpeg…".into(),
                fps: 0.0,
                last_frame_at: None,
                dup_streak: 0,
            }),
            cond: Condvar::new(),
        }
    }

    fn snapshot(&self) -> (Option<Bytes>, String, u64, u64, u64) {
        let g = self.inner.lock().unwrap();
        (
            g.frame.clone(),
            g.error.clone(),
            g.frames,
            g.rejected,
            g.raw_frames,
        )
    }

    fn metrics(&self) -> (f64, f64) {
        let g = self.inner.lock().unwrap();
        let age = g
            .last_frame_at
            .map(|t| t.elapsed().as_secs_f64())
            .unwrap_or(0.0);
        (g.fps, age)
    }

    fn dup_streak(&self) -> u64 {
        self.inner.lock().unwrap().dup_streak
    }

    fn wait_frame(&self, after: u64, timeout: Duration) -> (Option<Bytes>, u64) {
        let mut g = self.inner.lock().unwrap();
        if g.frames <= after {
            let (guard, _) = self.cond.wait_timeout(g, timeout).unwrap();
            g = guard;
        }
        (g.frame.clone(), g.frames)
    }

    fn set_frame(&self, frame: Bytes) {
        let (ok, reason) = frame_quality(&frame);
        let now = Instant::now();
        let mut g = self.inner.lock().unwrap();
        g.raw_frames += 1;
        if !ok {
            g.rejected += 1;
            if g.frames == 0 {
                g.error = format!(
                    "{reason} — camera RTSP grudge? \
                     Unplug/replug H3BA or wait 2–10 min with no RTSP clients."
                );
            }
            return;
        }
        if g.frame.as_ref() == Some(&frame) {
            g.dup_streak += 1;
        } else {
            g.dup_streak = 0;
        }
        if let Some(prev) = g.last_frame_at {
            let delta = now.duration_since(prev).as_secs_f64();
            if delta > 0.0 {
                let instant = 1.0 / delta;
                g.fps = if g.fps == 0.0 {
                    instant
                } else {
                    g.fps + 0.1 * (instant - g.fps)
                };
            }
        }
        g.last_frame_at = Some(now);
        g.frame = Some(frame);
        g.frames += 1;
        g.error.clear();
        self.cond.notify_all();
    }

    fn set_error(&self, msg: String) {
        self.inner.lock().unwrap().error = msg;
    }

    fn parse_jpegs(buf: &[u8]) -> (Vec<Bytes>, Vec<u8>) {
        let mut frames = Vec::new();
        let mut i = 0;
        loop {
            let Some(rel_start) = find_marker(buf, i, &[0xff, 0xd8]) else {
                return (frames, buf[i..].to_vec());
            };
            let start = i + rel_start;
            let Some(rel_end) = find_marker(buf, start + 2, &[0xff, 0xd9]) else {
                return (frames, buf[start..].to_vec());
            };
            let end = start + 2 + rel_end;
            frames.push(Bytes::copy_from_slice(&buf[start..end + 2]));
            i = end + 2;
        }
    }

    fn consume_stdout(self: &Arc<Self>, mut stdout: impl Read, stop: &AtomicBool) {
        let mut leftover = Vec::new();
        let mut chunk = [0u8; 16384];
        while !stop.load(Ordering::Relaxed) {
            match stdout.read(&mut chunk) {
                Ok(0) => {
                    self.set_error("RTSP stream ended".into());
                    break;
                }
                Ok(n) => {
                    leftover.extend_from_slice(&chunk[..n]);
                    let (parsed, rest) = Self::parse_jpegs(&leftover);
                    leftover = rest;
                    for frame in parsed {
                        self.set_frame(frame);
                    }
                }
                Err(_) => {
                    self.set_error("RTSP stream read error".into());
                    break;
                }
            }
        }
    }
}

fn find_marker(buf: &[u8], from: usize, marker: &[u8]) -> Option<usize> {
    buf[from..]
        .windows(marker.len())
        .position(|w| w == marker)
}

fn loopback_dev() -> Option<String> {
    let dir = Path::new("/sys/class/video4linux");
    let mut entries: Vec<_> = std::fs::read_dir(dir)
        .ok()?
        .filter_map(|e| e.ok())
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .filter(|n| n.starts_with("video"))
        .collect();
    entries.sort();
    for name in entries {
        let label = std::fs::read_to_string(dir.join(&name).join("name")).ok()?;
        if label.trim() == "Huddly L1" {
            return Some(format!("/dev/{name}"));
        }
    }
    None
}

fn rtsp_port_open(ip: &str, timeout: Duration) -> bool {
    let Ok(mut s) = TcpStream::connect_timeout(&format!("{ip}:554").parse().unwrap(), timeout)
    else {
        return false;
    };
    let _ = s.set_read_timeout(Some(timeout));
    if s.write_all(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n").is_err() {
        return false;
    }
    let mut buf = [0u8; 64];
    matches!(s.read(&mut buf), Ok(n) if n > 0)
}

fn resolve_stream(iface: &str, width: u32, height: u32) -> Option<(String, String)> {
    let host_ip = iface_host_ip(iface);
    let ip = discover_camera_ip(iface, &host_ip, Duration::from_secs(2))?;
    if !rtsp_port_open(&ip, Duration::from_secs(2)) {
        info!("camera {ip}: RTSP port not answering; waiting");
        return None;
    }
    let url = resolve_url(&ip, width, height);
    Some((ip, url))
}

fn notify_desktop(device: &str) {
    let _ = Command::new("udevadm")
        .args(["trigger", "--action=change", &format!("--name-match={device}")])
        .output();
    let out = Command::new("loginctl")
        .args(["list-sessions", "--no-legend"])
        .output()
        .ok();
    let Some(out) = out else { return };
    let text = String::from_utf8_lossy(&out.stdout);
    for line in text.lines() {
        let fields: Vec<_> = line.split_whitespace().collect();
        if fields.len() < 4 {
            continue;
        }
        let (sid, uid) = (fields[0], fields[1]);
        let props = Command::new("loginctl")
            .args(["show", sid, "-p", "State", "-p", "Type"])
            .output()
            .ok();
        let Some(props) = props else { continue };
        let props = String::from_utf8_lossy(&props.stdout);
        if !props.contains("State=active") {
            continue;
        }
        if !props.contains("Type=x11") && !props.contains("Type=wayland") {
            continue;
        }
        let _ = Command::new("runuser")
            .args([
                "-u",
                uid,
                "--",
                "env",
                &format!("XDG_RUNTIME_DIR=/run/user/{uid}"),
                &format!("DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus"),
                "systemctl",
                "--user",
                "try-restart",
                "pipewire.service",
                "wireplumber.service",
            ])
            .output();
        info!("refreshed desktop camera monitors for session {sid}");
    }
}

fn device_in_use(device: &str, exclude_pids: &HashSet<u32>) -> bool {
    let result = Command::new("fuser").arg(device).output();
    let Ok(result) = result else {
        return false;
    };
    if !result.status.success() {
        return false;
    }
    let text = String::from_utf8_lossy(&result.stdout);
    let pids: HashSet<u32> = text
        .split_whitespace()
        .filter_map(|p| p.parse().ok())
        .collect();
    !pids.difference(exclude_pids).collect::<Vec<_>>().is_empty()
}

#[derive(Clone)]
struct HttpState {
    reader: Arc<FrameReader>,
    status: Arc<Mutex<StatusSnapshot>>,
}

#[derive(Clone, Default)]
struct StatusSnapshot {
    session_uptime_s: f64,
    mirror_alive: bool,
}

async fn handle_index() -> Html<&'static str> {
    Html(
        "<!DOCTYPE html><html><head><meta charset=utf-8>\
         <title>Huddly L1</title></head><body>\
         <h1>Huddly L1 relay</h1>\
         <img src='/frame.jpg' style='max-width:96vw'>\
         <script>setInterval(()=>{\
         const i=document.querySelector('img');\
         i.src='/frame.jpg?'+Date.now()},33)</script>\
         </body></html>",
    )
}

async fn handle_frame(AxumState(st): AxumState<HttpState>) -> Response {
    let (frame, err, _, _, _) = st.reader.snapshot();
    match frame {
        Some(f) => Response::builder()
            .status(StatusCode::OK)
            .header(header::CONTENT_TYPE, "image/jpeg")
            .header(header::CACHE_CONTROL, "no-store")
            .body(Body::from(f))
            .unwrap(),
        None => Response::builder()
            .status(StatusCode::SERVICE_UNAVAILABLE)
            .header(header::CONTENT_TYPE, "text/plain; charset=utf-8")
            .body(Body::from(err))
            .unwrap(),
    }
}

async fn handle_status(AxumState(st): AxumState<HttpState>) -> impl IntoResponse {
    let (frame, err, count, rejected, _) = st.reader.snapshot();
    let (fps, age) = st.reader.metrics();
    let snap = st.status.lock().unwrap().clone();
    axum::Json(json!({
        "frames": count,
        "rejected_black": rejected,
        "live": frame.is_some(),
        "error": err,
        "fps": (fps * 100.0).round() / 100.0,
        "last_frame_age_s": (age * 100.0).round() / 100.0,
        "identical_frames": st.reader.dup_streak(),
        "session_uptime_s": (snap.session_uptime_s * 10.0).round() / 10.0,
        "mirror_alive": snap.mirror_alive,
    }))
}

async fn handle_stream(AxumState(st): AxumState<HttpState>) -> Response {
    let reader = st.reader.clone();
    let stream = async_stream::stream! {
        let mut count = 0u64;
        loop {
            let reader2 = reader.clone();
            let after = count;
            let (frame, new_count) = tokio::task::spawn_blocking(move || {
                reader2.wait_frame(after, Duration::from_secs(1))
            })
            .await
            .unwrap_or((None, count));
            count = new_count;
            let Some(frame) = frame else { continue };
            let header = format!(
                "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {}\r\n\r\n",
                frame.len()
            );
            yield Ok::<_, std::io::Error>(Bytes::from(header));
            yield Ok(frame);
            yield Ok(Bytes::from_static(b"\r\n"));
        }
    };
    Response::builder()
        .status(StatusCode::OK)
        .header(
            header::CONTENT_TYPE,
            "multipart/x-mixed-replace;boundary=frame",
        )
        .body(Body::from_stream(stream))
        .unwrap()
}

struct RelaySupervisor {
    width: u32,
    height: u32,
    #[allow(dead_code)]
    fps: u32,
    jpeg_q: String,
    stall_timeout: f64,
    freeze_dup_frames: u64,
    state: RelayState,
    child: Option<Child>,
    reader: Arc<FrameReader>,
    reader_stop: Arc<AtomicBool>,
    reader_thread: Option<thread::JoinHandle<()>>,
    session_started_at: Option<Instant>,
    last_frame_at: Instant,
    last_frame_count: u64,
    last_raw_count: u64,
    last_raw_at: Instant,
    stall_restarts: u32,
    last_fps_log_at: Instant,
    advertised_format: String,
    format_changed: bool,
    notified_devices: HashSet<String>,
    mirror: Option<Child>,
    mirror_device: String,
    mirror_restarted_at: Instant,
    status: Arc<Mutex<StatusSnapshot>>,
    http_shutdown: Option<watch::Sender<bool>>,
}

impl RelaySupervisor {
    fn new(width: u32, height: u32, fps: u32) -> Self {
        let now = Instant::now();
        Self {
            width,
            height,
            fps,
            jpeg_q: env_string("H3BA_JPEG_Q", "3"),
            stall_timeout: env_f64("H3BA_STALL_TIMEOUT", 8.0),
            freeze_dup_frames: env_usize("H3BA_FREEZE_FRAMES", 90) as u64,
            state: RelayState::WaitAdapter,
            child: None,
            reader: Arc::new(FrameReader::new()),
            reader_stop: Arc::new(AtomicBool::new(false)),
            reader_thread: None,
            session_started_at: None,
            last_frame_at: now,
            last_frame_count: 0,
            last_raw_count: 0,
            last_raw_at: now,
            stall_restarts: 0,
            last_fps_log_at: now,
            advertised_format: load_advertised_format(),
            format_changed: false,
            notified_devices: HashSet::new(),
            mirror: None,
            mirror_device: String::new(),
            mirror_restarted_at: now,
            status: Arc::new(Mutex::new(StatusSnapshot::default())),
            http_shutdown: None,
        }
    }

    fn start_http(&mut self, rt_handle: &tokio::runtime::Handle) {
        if self.http_shutdown.is_some() {
            return;
        }
        let (tx, mut rx) = watch::channel(true);
        self.http_shutdown = Some(tx);
        let state = HttpState {
            reader: self.reader.clone(),
            status: self.status.clone(),
        };
        let app = Router::new()
            .route("/", get(handle_index))
            .route("/index.html", get(handle_index))
            .route("/frame.jpg", get(handle_frame))
            .route("/stream.mjpg", get(handle_stream))
            .route("/status.json", get(handle_status))
            .with_state(state);
        let handle = rt_handle.clone();
        thread::spawn(move || {
            handle.block_on(async move {
                let listener = tokio::net::TcpListener::bind(("127.0.0.1", HTTP_PORT))
                    .await
                    .expect("bind MJPEG port");
                info!("MJPEG endpoint http://127.0.0.1:{HTTP_PORT}/frame.jpg");
                axum::serve(listener, app)
                    .with_graceful_shutdown(async move {
                        loop {
                            if !*rx.borrow() {
                                break;
                            }
                            if rx.changed().await.is_err() {
                                break;
                            }
                        }
                    })
                    .await
                    .ok();
            });
        });
    }

    fn stop_http(&mut self) {
        if let Some(tx) = self.http_shutdown.take() {
            let _ = tx.send(false);
        }
    }

    fn ffmpeg_cmd(&self, url: &str) -> Vec<String> {
        let mut filt = format!("scale={}:{}", self.width, self.height);
        if env_string("H3BA_BURN_TIME", "0") == "1" {
            filt.push_str(
                ",drawtext=fontfile=/usr/share/fonts/truetype/dejavu/\
                 DejaVuSans-Bold.ttf:text='%{localtime\\:%X}':\
                 x=16:y=16:fontsize=48:fontcolor=white:\
                 box=1:boxcolor=black@0.5:boxborderw=10",
            );
        }
        vec![
            "ffmpeg".into(),
            "-hide_banner".into(),
            "-loglevel".into(),
            "error".into(),
            "-rtsp_transport".into(),
            "tcp".into(),
            "-timeout".into(),
            "10000000".into(),
            "-fflags".into(),
            "nobuffer".into(),
            "-flags".into(),
            "low_delay".into(),
            "-max_delay".into(),
            "0".into(),
            "-reorder_queue_size".into(),
            "0".into(),
            "-i".into(),
            url.into(),
            "-map".into(),
            "0:v".into(),
            "-an".into(),
            "-vf".into(),
            filt,
            "-f".into(),
            "mjpeg".into(),
            "-q:v".into(),
            self.jpeg_q.clone(),
            "pipe:1".into(),
        ]
    }

    fn mirror_cmd(&self, device: &str) -> Vec<String> {
        vec![
            "ffmpeg".into(),
            "-hide_banner".into(),
            "-loglevel".into(),
            "error".into(),
            "-fflags".into(),
            "nobuffer".into(),
            "-f".into(),
            "mjpeg".into(),
            "-i".into(),
            format!("http://127.0.0.1:{HTTP_PORT}/stream.mjpg"),
            "-pix_fmt".into(),
            "yuyv422".into(),
            "-f".into(),
            "v4l2".into(),
            device.into(),
        ]
    }

    fn start_mirror(&mut self, device: &str) {
        self.stop_mirror();
        if !Path::new(device).exists() {
            return;
        }
        let cmd = self.mirror_cmd(device);
        match Command::new(&cmd[0])
            .args(&cmd[1..])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            Ok(child) => self.mirror = Some(child),
            Err(exc) => warn!("loopback mirror failed to start: {exc}"),
        }
    }

    fn stop_mirror(&mut self) {
        if let Some(mut child) = self.mirror.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }

    fn start_pipeline(&mut self, url: &str, device: &str) {
        let cmd = self.ffmpeg_cmd(url);
        info!("starting pipeline: {url} -> MJPEG + {device} mirror");
        self.reader_stop.store(false, Ordering::Relaxed);
        let mut child = Command::new(&cmd[0])
            .args(&cmd[1..])
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("spawn ffmpeg");
        let stdout = child.stdout.take().expect("ffmpeg stdout");
        let stop = self.reader_stop.clone();
        let reader = self.reader.clone();
        self.reader_thread = Some(thread::spawn(move || {
            reader.consume_stdout(stdout, &stop);
        }));
        self.child = Some(child);
        self.start_mirror(device);
        self.mirror_device = device.to_string();
        let now = Instant::now();
        self.session_started_at = Some(now);
        self.last_frame_at = now;
        self.last_frame_count = 0;
        self.last_raw_at = now;
        self.last_raw_count = 0;
        self.stall_restarts = 0;
        self.last_fps_log_at = now;
        let fmt = format!("{}x{}", self.width, self.height);
        if self.advertised_format.is_empty() {
            self.advertised_format = fmt.clone();
            save_advertised_format(&fmt);
        } else if fmt != self.advertised_format {
            self.format_changed = true;
        }
    }

    fn stop_pipeline(&mut self, record_end: bool) -> f64 {
        self.stop_mirror();
        self.reader_stop.store(true, Ordering::Relaxed);
        let mut backoff = get_backoff();
        if let Some(mut child) = self.child.take() {
            if record_end {
                if let Some(started) = self.session_started_at {
                    let lifetime = started.elapsed().as_secs_f64();
                    backoff = record_session_end(lifetime);
                }
            }
            let _ = child.kill();
            let _ = child.wait();
        }
        if let Some(handle) = self.reader_thread.take() {
            let _ = handle.join();
        }
        backoff
    }

    fn check_stall(&mut self) -> Option<String> {
        let (_, _, count, _, raw) = self.reader.snapshot();
        let now = Instant::now();
        if raw > self.last_raw_count {
            self.last_raw_count = raw;
            self.last_raw_at = now;
        }
        if count > self.last_frame_count {
            self.last_frame_count = count;
            self.last_frame_at = now;
        }
        if now.duration_since(self.last_raw_at).as_secs_f64() > self.stall_timeout {
            return Some(format!("no MJPEG data for {:.0}s", self.stall_timeout));
        }
        if now.duration_since(self.last_frame_at).as_secs_f64() > NO_GOOD_TIMEOUT {
            return Some(format!("no acceptable frames for {NO_GOOD_TIMEOUT:.0}s"));
        }
        let streak = self.reader.dup_streak();
        if streak >= self.freeze_dup_frames {
            return Some(format!(
                "{streak} byte-identical frames — dead RTSP session or camera wedge"
            ));
        }
        None
    }

    fn restart_from_stall(&mut self, reason: &str) {
        let healthy = self
            .session_started_at
            .map(|t| t.elapsed().as_secs_f64() >= HEALTHY_SESSION_S)
            .unwrap_or(false);
        if healthy {
            self.stall_restarts = 0;
        }
        let backoff = if self.stall_restarts == 0 {
            self.stall_restarts = 1;
            info!("{reason}; immediate session restart");
            self.stop_pipeline(false)
        } else {
            let hint = if reason.contains("identical") {
                "; if a fresh session stays frozen it is the camera wedge \
                 (gRPC Reset on :50051 or unplug/replug the H3BA)"
            } else {
                ""
            };
            info!("{reason}; session restart with cooldown{hint}");
            self.stop_pipeline(true)
        };
        self.state = if backoff > 0.0 {
            RelayState::Cooldown
        } else {
            RelayState::Connecting
        };
    }

    fn tick_streaming(&mut self) {
        let Some(child) = self.child.as_mut() else {
            self.state = RelayState::Connecting;
            return;
        };
        match child.try_wait() {
            Ok(Some(status)) => {
                let backoff = self.stop_pipeline(true);
                info!("pipeline exited ({status}); cooldown {backoff:.0}s");
                self.state = if backoff > 0.0 {
                    RelayState::Cooldown
                } else {
                    RelayState::Connecting
                };
                return;
            }
            Ok(None) => {}
            Err(_) => {}
        }
        if let Some(reason) = self.check_stall() {
            self.restart_from_stall(&reason);
            return;
        }
        let now = Instant::now();
        if now.duration_since(self.last_fps_log_at).as_secs_f64() >= FPS_LOG_INTERVAL {
            self.last_fps_log_at = now;
            let (fps, age) = self.reader.metrics();
            info!("stream fps~{fps:.1}, last good frame {age:.1}s ago");
        }
        let mirror_dead = match self.mirror.as_mut() {
            Some(m) => matches!(m.try_wait(), Ok(Some(_))),
            None => false,
        };
        if mirror_dead && now.duration_since(self.mirror_restarted_at).as_secs_f64() > 5.0 {
            info!("loopback mirror exited; restarting");
            self.mirror_restarted_at = now;
            let device = self.mirror_device.clone();
            self.start_mirror(&device);
        }
        let uptime = self
            .session_started_at
            .filter(|_| self.state == RelayState::Streaming)
            .map(|t| t.elapsed().as_secs_f64())
            .unwrap_or(0.0);
        let mirror_alive = matches!(
            self.mirror.as_mut().map(|m| m.try_wait()),
            Some(Ok(None))
        );
        *self.status.lock().unwrap() = StatusSnapshot {
            session_uptime_s: uptime,
            mirror_alive,
        };
    }

    async fn tick_connecting(&mut self, iface: &str, running: &watch::Receiver<bool>) {
        let backoff = get_backoff();
        if backoff > 0.0 {
            info!("camera cool-down: waiting {backoff:.0}s before reconnecting");
            sleep_chunked(backoff, running).await;
            if !*running.borrow() {
                return;
            }
        }
        let Some((ip, url)) = resolve_stream(iface, self.width, self.height) else {
            tokio::time::sleep(Duration::from_secs_f64(POLL_DISCOVERY)).await;
            return;
        };
        let device = loopback_dev().unwrap_or_else(|| "/dev/video10".into());
        tokio::time::sleep(Duration::from_secs(1)).await;
        self.start_pipeline(&url, &device);
        info!("streaming from {ip}");
        tokio::time::sleep(Duration::from_secs(3)).await;
        let alive = self
            .child
            .as_mut()
            .and_then(|c| c.try_wait().ok())
            .map(|s| s.is_none())
            .unwrap_or(false);
        if alive {
            let mut relay_pids = HashSet::new();
            relay_pids.insert(std::process::id());
            if let Some(c) = &self.child {
                relay_pids.insert(c.id());
            }
            if let Some(m) = &self.mirror {
                relay_pids.insert(m.id());
            }
            if self.format_changed
                || (!self.notified_devices.contains(&device)
                    && !device_in_use(&device, &relay_pids))
            {
                if self.format_changed {
                    info!(
                        "loopback format now {}x{}; refreshing desktop camera monitors",
                        self.width, self.height
                    );
                }
                notify_desktop(&device);
                if self.format_changed {
                    self.format_changed = false;
                    self.advertised_format = format!("{}x{}", self.width, self.height);
                    save_advertised_format(&self.advertised_format);
                }
            }
            self.notified_devices.insert(device);
            self.state = RelayState::Streaming;
        } else {
            let backoff = self.stop_pipeline(true);
            info!("pipeline failed to start; cooldown {backoff:.0}s");
            self.state = if backoff > 0.0 {
                RelayState::Cooldown
            } else {
                RelayState::Connecting
            };
        }
    }
}

pub async fn run() -> Result<()> {
    let width = env_u32("H3BA_WIDTH", 1280);
    let height = env_u32("H3BA_HEIGHT", 720);
    let fps = env_u32("H3BA_FPS", 30);
    let _ = (VID, PID);

    let (run_tx, run_rx) = watch::channel(true);
    {
        let run_tx = run_tx.clone();
        tokio::spawn(async move {
            tokio::signal::ctrl_c().await.ok();
            let _ = run_tx.send(false);
        });
    }
    {
        let run_tx = run_tx.clone();
        tokio::spawn(async move {
            if let Ok(mut sig) =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
            {
                sig.recv().await;
                let _ = run_tx.send(false);
            }
        });
    }

    let mut lease = SessionLease::new(true);
    if !lease.acquire().context("acquire RTSP lease")? {
        warn!("failed to acquire RTSP session lease");
        return Ok(());
    }
    reap_legacy_relays();

    let rt = tokio::runtime::Handle::current();
    let mut supervisor = RelaySupervisor::new(width, height, fps);
    supervisor.start_http(&rt);
    info!("supervisor starting ({width}x{height}@{fps})");

    while *run_rx.borrow() {
        let Some(iface) = find_h3ba_iface() else {
            if supervisor.child.is_some() {
                supervisor.stop_pipeline(false);
                info!("adapter unplugged; stopping pipeline");
            }
            supervisor.notified_devices.clear();
            reset_cooldown();
            supervisor.state = RelayState::WaitAdapter;
            tokio::time::sleep(Duration::from_secs_f64(POLL_NO_ADAPTER)).await;
            continue;
        };

        if loopback_dev().is_none() {
            if supervisor.child.is_some() {
                supervisor.stop_pipeline(false);
            }
            supervisor.notified_devices.clear();
            if supervisor.state != RelayState::WaitLoopback {
                info!("no v4l2loopback 'Huddly L1' device; see docs for v4l2loopback setup");
            }
            supervisor.state = RelayState::WaitLoopback;
            tokio::time::sleep(Duration::from_secs_f64(POLL_NO_ADAPTER)).await;
            continue;
        }

        if !has_ipv4(&iface) {
            ensure_addr(&iface, HOST_ADDR);
        }

        match supervisor.state {
            RelayState::Streaming => {
                supervisor.tick_streaming();
                tokio::time::sleep(Duration::from_secs_f64(POLL_STREAMING)).await;
            }
            RelayState::Connecting | RelayState::Cooldown | RelayState::WaitAdapter | RelayState::WaitLoopback => {
                supervisor.state = RelayState::Connecting;
                supervisor.tick_connecting(&iface, &run_rx).await;
            }
        }
    }

    supervisor.stop_pipeline(false);
    supervisor.stop_http();
    lease.release();
    info!("supervisor stopped");
    Ok(())
}
