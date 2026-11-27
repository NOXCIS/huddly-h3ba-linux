#!/usr/bin/env python3
"""View the Huddly camera feed in a browser.

Default (consumer mode): reads frames from the h3ba-relay service MJPEG
endpoint — no RTSP session opened. Multiple browser tabs share the relay.

Standalone mode (--standalone): opens the single RTSP session directly when
the relay service is stopped. Uses the shared session lease and cooldown.

Examples:
  ./tests/rtsp-browser-view.py
  ./tests/rtsp-browser-view.py --standalone
  ./tests/rtsp-browser-view.py --standalone --rtsp 'rtsp://169.254.73.50:554/main-video?width=1280&height=720'
  ./tests/rtsp-browser-view.py --no-browser --port 9000
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

REPO_TOOLS = Path(__file__).resolve().parents[1] / "archive" / "pre-rust-python-tools"
LIB = Path("/usr/local/lib/huddly-h3ba")
RELAY_URL = "http://127.0.0.1:8766"
PORT = 8767

INDEX_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Huddly L1</title>
<style>
  body { background:#111; color:#9f9; font-family:sans-serif; text-align:center; margin:0; padding:1em; }
  img { max-width:96vw; max-height:78vh; border:2px solid #4c4; background:#000; }
  #status { font-size:1.1em; padding:0.5em; white-space:pre-wrap; }
  p { font-size:0.9em; color:#7a7; word-break:break-all; }
  img.hidden { display:none; }
</style>
</head>
<body>
<h1>__TITLE__</h1>
<div id="status">connecting…</div>
<img id="v" class="hidden" alt="camera stream">
<p>__SOURCE__</p>
<script>
const st = document.getElementById("status");
const img = document.getElementById("v");
let frames = 0, lastUrl = "";
async function tick() {
  try {
    const r = await fetch("/frame.jpg?" + Date.now(), { cache: "no-store" });
    if (!r.ok) {
      img.classList.add("hidden");
      st.textContent = "waiting:\\n" + (await r.text());
      document.title = "waiting";
      return;
    }
    const blob = await r.blob();
    if (lastUrl) URL.revokeObjectURL(lastUrl);
    lastUrl = URL.createObjectURL(blob);
    img.src = lastUrl;
    img.classList.remove("hidden");
    frames++;
    const s = await fetch("/status.json").then(r => r.json()).catch(() => null);
    const rej = s ? ("  rejected=" + s.rejected_black) : "";
    st.textContent = "LIVE  frames=" + frames + rej;
    document.title = "LIVE";
  } catch (e) {
    st.textContent = "error: " + e;
    document.title = "error";
  }
}
setInterval(tick, 33);
tick();
</script>
</body>
</html>
"""


def _import_frame():
    for path in (REPO_TOOLS, LIB):
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))
    from h3ba_frame import frame_quality

    return frame_quality


def _import_session():
    for path in (REPO_TOOLS, LIB):
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))
    from h3ba_session import SessionLease, get_backoff, record_session_end

    return SessionLease, get_backoff, record_session_end


def relay_reachable() -> bool:
    try:
        with urllib.request.urlopen(f"{RELAY_URL}/status.json", timeout=2) as resp:
            data = json.loads(resp.read())
            return bool(data.get("live") or data.get("frames", 0) > 0)
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return False


def relay_active() -> bool:
    r = subprocess.run(
        ["systemctl", "is-active", "h3ba-relay"],
        capture_output=True, text=True, check=False,
    )
    return r.stdout.strip() == "active"


def need(name: str) -> None:
    if not shutil.which(name):
        sys.exit(f"missing {name}")


def resolve_rtsp_url(rtsp: str | None, camera_ip: str | None) -> str:
    if rtsp:
        return rtsp
    if camera_ip:
        return query_stream_url(camera_ip)

    for path in (REPO_TOOLS, LIB):
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))
    try:
        from h3ba_discover import discover_camera_ip, find_h3ba_iface, iface_host_ip
        from h3ba_stream import get_stream_url
    except ImportError as exc:
        sys.exit(
            "cannot import h3ba_discover/h3ba_stream "
            f"({exc}). Pass --rtsp URL or install the driver (sudo driver/install-h3ba.sh)."
        )

    iface = find_h3ba_iface()
    if not iface:
        sys.exit("H3BA network interface not found. Is the adapter plugged in?")
    host_ip = iface_host_ip(iface)
    ip = discover_camera_ip(iface, host_ip)
    if not ip:
        sys.exit(f"No camera found on {iface} ({host_ip}).")
    print(f"Camera: {ip}")
    url = get_stream_url(ip)
    print(f"Stream: {url}")
    return url


def query_stream_url(camera_ip: str, width: int = 1280, height: int = 720) -> str:
    for base in (REPO_TOOLS, LIB):
        script = base / "h3ba_stream.py"
        if script.is_file():
            out = subprocess.check_output(
                [sys.executable, str(script), camera_ip, "--width", str(width), "--height", str(height)],
                text=True,
            )
            return out.strip()
    sys.path.insert(0, str(LIB))
    from h3ba_stream import get_stream_url

    return get_stream_url(camera_ip, width, height)


class RelayProxyReader:
    """Fetch frames from the relay service MJPEG endpoint."""

    def __init__(self, relay_base: str = RELAY_URL) -> None:
        self._relay = relay_base.rstrip("/")
        self._lock = threading.Lock()
        self._frame: bytes | None = None
        self._frames = 0
        self._rejected = 0
        self._error = "waiting for relay…"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="relay-proxy", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> tuple[bytes | None, str, int, int]:
        with self._lock:
            return self._frame, self._error, self._frames, self._rejected

    def _accept(self, frame: bytes) -> None:
        with self._lock:
            self._frame = frame
            self._frames += 1
            self._error = ""

    def _relay_status(self) -> dict | None:
        try:
            with urllib.request.urlopen(f"{self._relay}/status.json", timeout=2) as resp:
                return json.loads(resp.read())
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                with urllib.request.urlopen(
                    f"{self._relay}/frame.jpg", timeout=5,
                ) as resp:
                    if resp.status != 200:
                        with self._lock:
                            self._error = f"relay returned HTTP {resp.status}"
                        time.sleep(1.0)
                        continue
                    self._accept(resp.read())
            except urllib.error.HTTPError as exc:
                body = exc.read().decode(errors="replace").strip()
                status = self._relay_status()
                hint = ""
                if status and not status.get("live"):
                    hint = status.get("error") or ""
                    rej = status.get("rejected_black")
                    if rej:
                        hint = f"{hint} (rejected={rej})".strip()
                with self._lock:
                    self._error = body or hint or f"HTTP {exc.code}"
            except (urllib.error.URLError, OSError) as exc:
                with self._lock:
                    self._error = (
                        f"relay not reachable ({exc}). "
                        "Start: sudo systemctl start h3ba-relay"
                    )
            time.sleep(0.033)


class FrameReader:
    """Standalone RTSP reader (one session, shared lease)."""

    def __init__(self, rtsp_url: str) -> None:
        self.rtsp_url = rtsp_url
        self._lock = threading.Lock()
        self._frame: bytes | None = None
        self._frames = 0
        self._rejected = 0
        self._error = "starting ffmpeg…"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="rtsp-reader", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> tuple[bytes | None, str, int, int]:
        with self._lock:
            return self._frame, self._error, self._frames, self._rejected

    def _set_frame(self, frame: bytes) -> None:
        frame_quality = _import_frame()
        ok, reason = frame_quality(frame)
        with self._lock:
            if not ok:
                self._rejected += 1
                if self._frames == 0:
                    self._error = reason or "bad frame"
                return
            self._frame = frame
            self._frames += 1
            self._error = ""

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

    def _run(self) -> None:
        SessionLease, get_backoff, record_session_end = _import_session()
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-rtsp_transport", "tcp", "-timeout", "10000000",
            "-i", self.rtsp_url,
            "-an", "-f", "mjpeg", "-q:v", "5", "pipe:1",
        ]
        session_start = 0.0
        while not self._stop.is_set():
            backoff = get_backoff()
            if backoff > 0:
                self._set_error(f"camera cool-down: {backoff:.0f}s…")
                for _ in range(int(backoff)):
                    if self._stop.is_set():
                        return
                    time.sleep(1.0)
            lease = SessionLease(blocking=False)
            if not lease.acquire():
                self._set_error("another process holds the RTSP session lease")
                time.sleep(2.0)
                continue
            self._set_error("connecting to RTSP…")
            session_start = time.monotonic()
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert proc.stdout is not None
            leftover = b""
            try:
                while not self._stop.is_set():
                    chunk = proc.stdout.read(16384)
                    if not chunk:
                        err = proc.stderr.read().decode(errors="replace").strip() if proc.stderr else ""
                        self._set_error(err or "RTSP stream ended")
                        break
                    leftover += chunk
                    parsed, leftover = self._parse_jpegs(leftover)
                    for frame in parsed:
                        self._set_frame(frame)
            finally:
                proc.kill()
                proc.wait()
                record_session_end(time.monotonic() - session_start)
                lease.release()
            if not self._stop.is_set():
                time.sleep(2.0)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self.send_index()
        elif path == "/frame.jpg":
            self.send_frame()
        elif path == "/status.json":
            self.send_status()
        else:
            self.send_error(404)

    def send_index(self) -> None:
        title = self.server.title  # type: ignore[attr-defined]
        source = self.server.source  # type: ignore[attr-defined]
        body = (
            INDEX_HTML.replace("__TITLE__", title)
            .replace("__SOURCE__", source)
            .encode()
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_frame(self) -> None:
        frame, err, _, _ = self.server.reader.snapshot()  # type: ignore[attr-defined]
        if not frame:
            self.send_response(503)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write((err or "no frame yet").encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(frame)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(frame)

    def send_status(self) -> None:
        frame, err, count, rejected = self.server.reader.snapshot()  # type: ignore[attr-defined]
        body = json.dumps(
            {"frames": count, "rejected_black": rejected, "live": frame is not None, "error": err}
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


def open_browser(url: str) -> None:
    for cmd in ("firefox-esr", "firefox", "chromium", "google-chrome"):
        if shutil.which(cmd):
            subprocess.Popen(
                [cmd, url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            print(f"opened {url} ({cmd})")
            return
    webbrowser.open(url)
    print(f"opened {url}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--standalone", action="store_true",
                        help="Open RTSP directly (stop h3ba-relay first)")
    parser.add_argument("--rtsp", help="RTSP URL (standalone only)")
    parser.add_argument("--camera-ip", help="Camera IPv4 (standalone only)")
    parser.add_argument("--relay-url", default=RELAY_URL,
                        help=f"Relay MJPEG base URL (default {RELAY_URL})")
    parser.add_argument("--port", type=int, default=PORT,
                        help=f"HTTP port for this viewer (default {PORT})")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if args.standalone:
        if relay_active():
            sys.exit(
                "h3ba-relay is active and owns RTSP.\n"
                "  sudo systemctl stop h3ba-relay   # then retry --standalone\n"
                "Or use consumer mode (no flag): ./tests/rtsp-browser-view.py"
            )
        need("ffmpeg")
        rtsp_url = resolve_rtsp_url(args.rtsp, args.camera_ip)
        reader: RelayProxyReader | FrameReader = FrameReader(rtsp_url)
        title = "RTSP live (standalone)"
        source = rtsp_url
        print("Standalone mode: one RTSP session. Ctrl+C to stop.")
    else:
        if not relay_active() and not relay_reachable():
            sys.exit(
                "h3ba-relay is not running.\n"
                "  sudo systemctl start h3ba-relay\n"
                "Or use --standalone (stops sharing with Cheese/OBS)."
            )
        reader = RelayProxyReader(args.relay_url)
        title = "Huddly L1 (relay consumer)"
        source = f"{args.relay_url}/frame.jpg — no extra RTSP session"
        print(f"Consumer mode: frames from {args.relay_url}")
        print("Works alongside Cheese/Firefox on /dev/video10. Ctrl+C to stop.")

    reader.start()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.reader = reader  # type: ignore[attr-defined]
    server.title = title  # type: ignore[attr-defined]
    server.source = source  # type: ignore[attr-defined]

    url = f"http://127.0.0.1:{args.port}/"
    print(f"serving on {url}")
    if not args.no_browser:
        threading.Timer(0.5, open_browser, args=(url,)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        reader.stop()
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
