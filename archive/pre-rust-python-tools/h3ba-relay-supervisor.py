#!/usr/bin/env python3
"""Huddly H3BA plug-and-play virtual webcam supervisor.

Runs as a systemd service. Whenever the H3BA adapter is plugged in (and an L1/S1
is connected to it), keeps a single RTSP session alive, decodes once, and
duplicates frames to:
  - v4l2loopback /dev/video10 ("Huddly L1") for desktop apps via PipeWire
  - local HTTP MJPEG endpoint (:8766/frame.jpg) for browsers/tests

State machine:
    WAIT_ADAPTER  - no H3BA network interface; idle low-frequency polling
    WAIT_LOOPBACK - adapter present but no v4l2loopback device
    COOLDOWN      - camera reconnect grudge; waiting before next session
    CONNECTING    - discovering camera / starting ffmpeg
    STREAMING     - ffmpeg running; watched via MJPEG frame counter
"""

from __future__ import annotations

import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time
from enum import Enum, auto
from pathlib import Path

from h3ba_frame import frame_quality
from h3ba_session import (
    RUN_DIR,
    SessionLease,
    get_backoff,
    record_session_end,
    reap_legacy_relays,
    reset_cooldown,
)

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
VID = "2bd9"
PID = "ba5e"
HOST_ADDR = "169.254.1.1/16"
HTTP_PORT = 8766

POLL_NO_ADAPTER = 5.0
POLL_DISCOVERY = 5.0
POLL_STREAMING = 2.0
STALL_TIMEOUT = float(os.environ.get("H3BA_STALL_TIMEOUT", "8"))
NO_GOOD_TIMEOUT = 60.0
HEALTHY_SESSION_S = 120.0
FPS_LOG_INTERVAL = 60.0
JPEG_Q = os.environ.get("H3BA_JPEG_Q", "3")
# Consecutive byte-identical frames (~3s at 30fps): the camera replays its
# buffer when it wedges, and ffmpeg re-writes its last encoded frame when
# the RTSP session dies — both are invisible to arrival counters.
FREEZE_DUP_FRAMES = int(os.environ.get("H3BA_FREEZE_FRAMES", "90"))
# Last loopback format the desktop monitors were refreshed for. PipeWire
# caches the v4l2 node's formats: if the producer switches resolution and
# nothing re-enumerates, apps keep capturing with the old geometry and the
# picture tears (1080p buffers read as 720p).
FORMAT_PATH = RUN_DIR / "loopback-format"


def load_advertised_format() -> str:
    try:
        return FORMAT_PATH.read_text().strip()
    except OSError:
        return ""


def save_advertised_format(fmt: str) -> None:
    try:
        FORMAT_PATH.write_text(fmt + "\n")
    except OSError:
        pass


running = True


def log(msg: str) -> None:
    print(f"h3ba-relay[{os.getpid()}]: {msg}", flush=True)


def _stop(*_: object) -> None:
    global running
    running = False


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)


class State(Enum):
    WAIT_ADAPTER = auto()
    WAIT_LOOPBACK = auto()
    COOLDOWN = auto()
    CONNECTING = auto()
    STREAMING = auto()


def find_iface() -> str | None:
    for net in sorted(Path("/sys/class/net").glob("*")):
        vendor = net / "device/../idVendor"
        product = net / "device/../idProduct"
        try:
            if vendor.read_text().strip() == VID and product.read_text().strip() == PID:
                return net.name
        except OSError:
            continue
    return None


def has_ipv4(iface: str) -> bool:
    out = subprocess.run(
        ["ip", "-4", "addr", "show", "dev", iface],
        capture_output=True, text=True,
    ).stdout
    return "inet " in out


def ensure_addr(iface: str) -> None:
    if has_ipv4(iface):
        return
    subprocess.run(
        ["ip", "addr", "add", HOST_ADDR, "dev", iface],
        capture_output=True,
    )


def loopback_dev() -> str | None:
    for dev in sorted(Path("/sys/class/video4linux").glob("video*")):
        try:
            if (dev / "name").read_text().strip() == "Huddly L1":
                return f"/dev/{dev.name}"
        except OSError:
            continue
    return None


def run_tool(script: str, *args: str, timeout: float = 10.0) -> str | None:
    try:
        proc = subprocess.run(
            [sys.executable, str(TOOLS_DIR / script), *args],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    return out.splitlines()[-1] if out else None


def rtsp_port_open(ip: str, timeout: float = 2.0) -> bool:
    """Probe before connecting: a sick camera accepts TCP then closes on the
    first request; don't burn its (limited) session table on those."""
    import socket

    try:
        with socket.create_connection((ip, 554), timeout=timeout) as s:
            s.sendall(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n")
            data = s.recv(64)
            return bool(data)
    except OSError:
        return False


def resolve_stream(iface: str, width: int, height: int) -> tuple[str, str] | None:
    ip = run_tool("h3ba_discover.py", "--iface", iface, timeout=12.0)
    if not ip:
        return None
    if not rtsp_port_open(ip):
        log(f"camera {ip}: RTSP port not answering; waiting")
        return None
    url = run_tool("h3ba_stream.py", ip, "--width", str(width), "--height", str(height))
    if not url:
        url = f"rtsp://{ip}:554/main-video?width={width}&height={height}"
    return ip, url


def notify_desktop(device: str) -> None:
    """Re-announce the loopback camera once capture caps go live."""
    subprocess.run(
        ["udevadm", "trigger", "--action=change", f"--name-match={device}"],
        capture_output=True,
    )
    out = subprocess.run(
        ["loginctl", "list-sessions", "--no-legend"],
        capture_output=True, text=True,
    ).stdout
    for line in out.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        sid, uid = fields[0], fields[1]
        props = subprocess.run(
            ["loginctl", "show", sid, "-p", "State", "-p", "Type"],
            capture_output=True, text=True,
        ).stdout
        if "State=active" not in props:
            continue
        if "Type=x11" not in props and "Type=wayland" not in props:
            continue
        subprocess.run(
            [
                "runuser", "-u", uid, "--", "env",
                f"XDG_RUNTIME_DIR=/run/user/{uid}",
                f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
                "systemctl", "--user", "try-restart",
                "pipewire.service", "wireplumber.service",
            ],
            capture_output=True,
        )
        log(f"refreshed desktop camera monitors for session {sid}")


def device_in_use(device: str, exclude_pids: frozenset[int] | None = None) -> bool:
    """True if a non-relay process holds the device open (e.g. Cheese, ffplay)."""
    result = subprocess.run(["fuser", device], capture_output=True, text=True)
    if result.returncode != 0:
        return False
    skip = exclude_pids or frozenset()
    pids = {int(p) for p in result.stdout.split() if p.isdigit()}
    return bool(pids - skip)


def sleep_chunked(seconds: float) -> None:
    """Sleep in 1s chunks so SIGTERM is honored promptly."""
    for _ in range(int(seconds)):
        if not running:
            break
        time.sleep(1.0)


class FrameReader:
    """Parse concatenated MJPEG frames from ffmpeg stdout."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._frame: bytes | None = None
        self._frames = 0
        self._raw_frames = 0
        self._rejected = 0
        self._error = "starting ffmpeg…"
        self._fps = 0.0
        self._last_frame_at = 0.0
        self._dup_streak = 0

    def snapshot(self) -> tuple[bytes | None, str, int, int, int]:
        """Return (last good frame, error, good frames, rejected, raw frames)."""
        with self._lock:
            return (
                self._frame,
                self._error,
                self._frames,
                self._rejected,
                self._raw_frames,
            )

    def metrics(self) -> tuple[float, float]:
        """Return (EMA fps, seconds since last good frame)."""
        with self._lock:
            age = (
                time.monotonic() - self._last_frame_at
                if self._last_frame_at
                else 0.0
            )
            return self._fps, age

    def dup_streak(self) -> int:
        """Consecutive accepted frames byte-identical to their predecessor."""
        with self._lock:
            return self._dup_streak

    def wait_frame(self, after: int, timeout: float) -> tuple[bytes | None, int]:
        """Block until a frame newer than `after` arrives (or timeout)."""
        with self._cond:
            if self._frames <= after:
                self._cond.wait(timeout)
            return self._frame, self._frames

    def _set_frame(self, frame: bytes) -> None:
        ok, reason = frame_quality(frame)
        now = time.monotonic()
        with self._lock:
            self._raw_frames += 1
            if not ok:
                self._rejected += 1
                if self._frames == 0:
                    self._error = (
                        f"{reason} — camera RTSP grudge? "
                        "Unplug/replug H3BA or wait 2–10 min with no RTSP clients."
                    )
                return
            if self._frame is not None and frame == self._frame:
                self._dup_streak += 1
            else:
                self._dup_streak = 0
            if self._last_frame_at:
                delta = now - self._last_frame_at
                if delta > 0:
                    instant = 1.0 / delta
                    self._fps = (
                        instant
                        if self._fps == 0.0
                        else self._fps + 0.1 * (instant - self._fps)
                    )
            self._last_frame_at = now
            self._frame = frame
            self._frames += 1
            self._error = ""
            self._cond.notify_all()

    def _set_error(self, msg: str) -> None:
        with self._lock:
            self._error = msg

    @staticmethod
    def _parse_jpegs(buf: bytes) -> tuple[list[bytes], bytes]:
        frames: list[bytes] = []
        i = 0
        while True:
            start = buf.find(b"\xff\xd8", i)
            if start < 0:
                return frames, buf[i:]
            end = buf.find(b"\xff\xd9", start + 2)
            if end < 0:
                return frames, buf[start:]
            frames.append(buf[start : end + 2])
            i = end + 2

    def consume_stdout(self, proc: subprocess.Popen[bytes], stop: threading.Event) -> None:
        assert proc.stdout is not None
        leftover = b""
        while not stop.is_set():
            chunk = proc.stdout.read(16384)
            if not chunk:
                err = proc.stderr.read().decode(errors="replace").strip() if proc.stderr else ""
                self._set_error(err or "RTSP stream ended")
                break
            leftover += chunk
            parsed, leftover = self._parse_jpegs(leftover)
            for frame in parsed:
                self._set_frame(frame)


class RelayHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send_index()
        elif path == "/frame.jpg":
            self._send_frame()
        elif path == "/stream.mjpg":
            self._send_stream()
        elif path == "/status.json":
            self._send_status()
        else:
            self.send_error(404)

    def _send_stream(self) -> None:
        """Multipart MJPEG stream (browsers and h3ba-uvc-gadget-feed.py)."""
        boundary = "frame"
        try:
            self.send_response(200)
            self.send_header(
                "Content-Type", f"multipart/x-mixed-replace;boundary={boundary}"
            )
            self.end_headers()
            count = 0
            while True:
                frame, count = self.server.reader.wait_frame(count, timeout=1.0)  # type: ignore[attr-defined]
                if not frame:
                    continue
                self.wfile.write(b"--" + boundary.encode() + b"\r\n")
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(frame)))
                self.end_headers()
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True
            return

    def _send_index(self) -> None:
        body = (
            "<!DOCTYPE html><html><head><meta charset=utf-8>"
            "<title>Huddly L1</title></head><body>"
            "<h1>Huddly L1 relay</h1>"
            "<img src='/frame.jpg' style='max-width:96vw'>"
            "<script>setInterval(()=>{"
            "const i=document.querySelector('img');"
            "i.src='/frame.jpg?'+Date.now()},33)</script>"
            "</body></html>"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_frame(self) -> None:
        frame, err, _, _, _ = self.server.reader.snapshot()  # type: ignore[attr-defined]
        if not frame:
            self.send_response(503)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write((err or "no good frame yet").encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(frame)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(frame)

    def _send_status(self) -> None:
        reader = self.server.reader  # type: ignore[attr-defined]
        frame, err, count, rejected, _ = reader.snapshot()
        fps, age = reader.metrics()
        supervisor = getattr(self.server, "supervisor", None)
        body = json.dumps(
            {
                "frames": count,
                "rejected_black": rejected,
                "live": frame is not None,
                "error": err,
                "fps": round(fps, 2),
                "last_frame_age_s": round(age, 2),
                "identical_frames": reader.dup_streak(),
                "session_uptime_s": (
                    round(supervisor.session_uptime(), 1) if supervisor else 0.0
                ),
                "mirror_alive": (
                    supervisor.mirror_alive() if supervisor else False
                ),
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        if args and str(args[0]).startswith("GET /frame.jpg"):
            return
        super().log_message(fmt, *args)


class RelaySupervisor:
    def __init__(self, width: int, height: int, fps: int) -> None:
        self.width = width
        self.height = height
        self.fps = fps
        self.state = State.WAIT_ADAPTER
        self.child: subprocess.Popen[bytes] | None = None
        self.reader = FrameReader()
        self._reader_stop = threading.Event()
        self._reader_thread: threading.Thread | None = None
        self._session_started_at = 0.0
        self._last_frame_at = 0.0
        self._last_frame_count = 0
        self._last_raw_count = 0
        self._last_raw_at = 0.0
        self._stall_restarts = 0
        self._last_fps_log_at = 0.0
        self._advertised_format = load_advertised_format()
        self._format_changed = False
        self._notified_devices: set[str] = set()
        self._current_ip = ""
        self._http_server: http.server.ThreadingHTTPServer | None = None
        self._http_thread: threading.Thread | None = None
        self._mirror: subprocess.Popen[bytes] | None = None
        self._mirror_device = ""
        self._mirror_restarted_at = 0.0
        self._lease = SessionLease(blocking=True)

    def _start_http(self) -> None:
        if self._http_server is not None:
            return
        server = http.server.ThreadingHTTPServer(("127.0.0.1", HTTP_PORT), RelayHandler)
        server.reader = self.reader  # type: ignore[attr-defined]
        server.supervisor = self  # type: ignore[attr-defined]
        self._http_server = server
        self._http_thread = threading.Thread(
            target=server.serve_forever, name="relay-http", daemon=True,
        )
        self._http_thread.start()
        log(f"MJPEG endpoint http://127.0.0.1:{HTTP_PORT}/frame.jpg")

    def _stop_http(self) -> None:
        if self._http_server is not None:
            self._http_server.shutdown()
            self._http_server = None
            self._http_thread = None

    def _ffmpeg_cmd(self, url: str, device: str) -> list[str]:
        filt = f"scale={self.width}:{self.height}"
        if os.environ.get("H3BA_BURN_TIME", "0") == "1":
            # Opt-in: burn the encode wallclock into every frame so the
            # on-screen time vs the viewer's clock measures end-to-end
            # latency directly (and exposes camera-side buffer replay
            # after RTSP session restarts, where the burned time jumps
            # back). Off by default — the overlay is a debugging aid.
            filt += (
                ",drawtext=fontfile=/usr/share/fonts/truetype/dejavu/"
                "DejaVuSans-Bold.ttf:text='%{localtime\\:%X}':"
                "x=16:y=16:fontsize=48:fontcolor=white:"
                "box=1:boxcolor=black@0.5:boxborderw=10"
            )
        # Single output on purpose. A v4l2loopback write blocks whenever
        # the loopback has no reader (or a stalled one); with the loopback
        # as the same ffmpeg's second output that stall froze the whole
        # graph — the MJPEG feed went silent for minutes and the camera
        # app showed a frozen frame. The loopback is now fed by a
        # separate sacrificial mirror process instead (_mirror_cmd).
        return [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-rtsp_transport", "tcp", "-timeout", "10000000",
            # Keep the RTSP demuxer from buffering: defaults add ~1-2s
            # of jitter/reorder latency on top of the camera's own queue.
            "-fflags", "nobuffer", "-flags", "low_delay",
            "-max_delay", "0", "-reorder_queue_size", "0",
            "-i", url,
            "-map", "0:v", "-an",
            "-vf", filt,
            "-f", "mjpeg", "-q:v", JPEG_Q, "pipe:1",
        ]

    def _mirror_cmd(self, device: str) -> list[str]:
        """Feed the v4l2loopback from our own MJPEG stream.

        Runs as a separate process so that a blocked loopback write can
        never stall the RTSP pipeline. A dead mirror is restarted in the
        streaming tick.
        """
        return [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-fflags", "nobuffer",
            "-f", "mjpeg", "-i", f"http://127.0.0.1:{HTTP_PORT}/stream.mjpg",
            "-pix_fmt", "yuyv422",
            "-f", "v4l2", device,
        ]

    def _start_mirror(self, device: str) -> None:
        self._stop_mirror()
        if not os.path.exists(device):
            return
        try:
            self._mirror = subprocess.Popen(
                self._mirror_cmd(device),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            log(f"loopback mirror failed to start: {exc}")
            self._mirror = None

    def _stop_mirror(self) -> None:
        if self._mirror is None:
            return
        self._mirror.terminate()
        try:
            self._mirror.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._mirror.kill()
            try:
                self._mirror.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        self._mirror = None

    def _start_pipeline(self, url: str, device: str) -> None:
        cmd = self._ffmpeg_cmd(url, device)
        log(f"starting pipeline: {url} -> MJPEG + {device} mirror")
        self._reader_stop.clear()
        self.child = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self._reader_thread = threading.Thread(
            target=self.reader.consume_stdout,
            args=(self.child, self._reader_stop),
            name="mjpeg-reader",
            daemon=True,
        )
        self._reader_thread.start()
        self._start_mirror(device)
        self._mirror_device = device
        self._session_started_at = time.monotonic()
        self._last_frame_at = self._session_started_at
        self._last_frame_count = 0
        self._last_raw_at = self._session_started_at
        self._last_raw_count = 0
        self._stall_restarts = 0
        self._last_fps_log_at = self._session_started_at
        fmt = f"{self.width}x{self.height}"
        if not self._advertised_format:
            self._advertised_format = fmt
            save_advertised_format(fmt)
        elif fmt != self._advertised_format:
            self._format_changed = True

    def _stop_pipeline(self, record_end: bool = True) -> float:
        """Stop ffmpeg; optionally record session end for cooldown ladder."""
        self._stop_mirror()
        self._reader_stop.set()
        backoff = get_backoff()
        if self.child is not None:
            if record_end and self._session_started_at > 0:
                lifetime = time.monotonic() - self._session_started_at
                backoff = record_session_end(lifetime)
            self.child.terminate()
            try:
                self.child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()
            self.child = None
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=2)
            self._reader_thread = None
        return backoff

    def _check_stall(self) -> str | None:
        """Return a restart reason when frames stopped arriving, else None.

        Raw JPEG arrivals are tracked separately from accepted frames so a
        dark scene (all frames rejected) does not trigger quick session
        churn; the no-good-frames timeout covers that case instead.
        """
        _, _, count, _, raw = self.reader.snapshot()
        now = time.monotonic()
        if raw > self._last_raw_count:
            self._last_raw_count = raw
            self._last_raw_at = now
        if count > self._last_frame_count:
            self._last_frame_count = count
            self._last_frame_at = now
        if now - self._last_raw_at > STALL_TIMEOUT:
            return f"no MJPEG data for {STALL_TIMEOUT:.0f}s"
        if now - self._last_frame_at > NO_GOOD_TIMEOUT:
            return f"no acceptable frames for {NO_GOOD_TIMEOUT:.0f}s"
        streak = self.reader.dup_streak()
        if streak >= FREEZE_DUP_FRAMES:
            return (
                f"{streak} byte-identical frames"
                " — dead RTSP session or camera wedge"
            )
        return None

    def _restart_from_stall(self, reason: str) -> None:
        """Stall: one immediate reconnect, then fall back to the grudge ladder."""
        now = time.monotonic()
        if now - self._session_started_at >= HEALTHY_SESSION_S:
            self._stall_restarts = 0
        if self._stall_restarts == 0:
            self._stall_restarts = 1
            log(f"{reason}; immediate session restart")
            backoff = self._stop_pipeline(record_end=False)
        else:
            hint = ""
            if "identical" in reason:
                hint = (
                    "; if a fresh session stays frozen it is the camera wedge"
                    " (gRPC Reset on :50051 or unplug/replug the H3BA)"
                )
            log(f"{reason}; session restart with cooldown{hint}")
            backoff = self._stop_pipeline(record_end=True)
        self.state = State.COOLDOWN if backoff > 0 else State.CONNECTING

    def _tick_streaming(self, iface: str) -> None:
        if self.child is None:
            self.state = State.CONNECTING
            return
        rc = self.child.poll()
        if rc is not None:
            backoff = self._stop_pipeline()
            log(f"pipeline exited (rc={rc}); cooldown {backoff:.0f}s")
            self.state = State.COOLDOWN if backoff > 0 else State.CONNECTING
            return
        reason = self._check_stall()
        if reason:
            self._restart_from_stall(reason)
            return
        now = time.monotonic()
        if now - self._last_fps_log_at >= FPS_LOG_INTERVAL:
            self._last_fps_log_at = now
            fps, age = self.reader.metrics()
            log(f"stream fps~{fps:.1f}, last good frame {age:.1f}s ago")
        if self._mirror is not None and self._mirror.poll() is not None:
            if now - self._mirror_restarted_at > 5.0:
                log("loopback mirror exited; restarting")
                self._mirror_restarted_at = now
                self._start_mirror(self._mirror_device)

    def _tick_connecting(self, iface: str) -> None:
        backoff = get_backoff()
        if backoff > 0:
            log(f"camera cool-down: waiting {backoff:.0f}s before reconnecting")
            sleep_chunked(backoff)
            if not running:
                return
        stream = resolve_stream(iface, self.width, self.height)
        if stream is None:
            time.sleep(POLL_DISCOVERY)
            return
        ip, url = stream
        self._current_ip = ip
        device = loopback_dev() or "/dev/video10"
        time.sleep(1.0)  # let exclusive_caps re-advertise OUTPUT caps
        self._start_pipeline(url, device)
        log(f"streaming from {ip}")
        time.sleep(3.0)  # let it fail fast if RTSP isn't up yet
        if self.child is not None and self.child.poll() is None:
            relay_pids = frozenset({os.getpid()})
            if self.child.pid is not None:
                relay_pids = relay_pids | {self.child.pid}
            if self._mirror is not None and self._mirror.pid is not None:
                relay_pids = relay_pids | {self._mirror.pid}
            if self._format_changed or (
                device not in self._notified_devices
                and not device_in_use(device, relay_pids)
            ):
                if self._format_changed:
                    log(
                        f"loopback format now {self.width}x{self.height}; "
                        "refreshing desktop camera monitors"
                    )
                notify_desktop(device)
                if self._format_changed:
                    self._format_changed = False
                    self._advertised_format = f"{self.width}x{self.height}"
                    save_advertised_format(self._advertised_format)
            self._notified_devices.add(device)
            self.state = State.STREAMING
        else:
            backoff = self._stop_pipeline()
            log(f"pipeline failed to start; cooldown {backoff:.0f}s")
            self.state = State.COOLDOWN if backoff > 0 else State.CONNECTING

    def session_uptime(self) -> float:
        if self._session_started_at > 0 and self.state == State.STREAMING:
            return time.monotonic() - self._session_started_at
        return 0.0

    def mirror_alive(self) -> bool:
        return self._mirror is not None and self._mirror.poll() is None

    def run(self) -> None:
        if not self._lease.acquire():
            log("failed to acquire RTSP session lease")
            return
        reap_legacy_relays()
        self._start_http()
        log(f"supervisor starting ({self.width}x{self.height}@{self.fps})")

        while running:
            iface = find_iface()

            if iface is None:
                if self.child is not None:
                    self._stop_pipeline(record_end=False)
                    log("adapter unplugged; stopping pipeline")
                self._notified_devices.clear()
                reset_cooldown()
                self.state = State.WAIT_ADAPTER
                time.sleep(POLL_NO_ADAPTER)
                continue

            if loopback_dev() is None:
                if self.child is not None:
                    self._stop_pipeline(record_end=False)
                self._notified_devices.clear()
                if self.state != State.WAIT_LOOPBACK:
                    log("no v4l2loopback 'Huddly L1' device; "
                        "see docs for v4l2loopback setup")
                self.state = State.WAIT_LOOPBACK
                time.sleep(POLL_NO_ADAPTER)
                continue

            if not has_ipv4(iface):
                ensure_addr(iface)

            if self.state == State.STREAMING:
                self._tick_streaming(iface)
                time.sleep(POLL_STREAMING)
            elif self.state in (State.CONNECTING, State.COOLDOWN, State.WAIT_ADAPTER, State.WAIT_LOOPBACK):
                self.state = State.CONNECTING
                self._tick_connecting(iface)
            else:
                time.sleep(POLL_DISCOVERY)

        self._stop_pipeline(record_end=False)
        self._stop_http()
        self._lease.release()
        log("supervisor stopped")


def main() -> int:
    width = int(os.environ.get("H3BA_WIDTH", "1280"))
    height = int(os.environ.get("H3BA_HEIGHT", "720"))
    fps = int(os.environ.get("H3BA_FPS", "30"))
    RelaySupervisor(width, height, fps).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
