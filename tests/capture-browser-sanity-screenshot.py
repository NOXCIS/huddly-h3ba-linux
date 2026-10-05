#!/usr/bin/env python3
"""Serve browser-cam-test.html and save the canvas frame the browser actually decodes."""

from __future__ import annotations

import argparse
import http.server
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SHOT = TESTS / "screenshots" / "browser_sanity_view.png"
PORT = 8765


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(TESTS), **kwargs)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        if self.path == "/save-frame":
            SHOT.parent.mkdir(parents=True, exist_ok=True)
            SHOT.write_bytes(body)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            print(f"saved browser frame -> {SHOT} ({len(body)} bytes)", flush=True)
            return
        if self.path == "/save-error":
            msg = body.decode("utf-8", "replace")
            print(f"browser: {msg}", flush=True)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        self.send_error(404)

    def log_message(self, fmt: str, *args) -> None:
        if args and str(args[0]).startswith("POST /save-frame"):
            return
        super().log_message(fmt, *args)


def open_firefox(url: str) -> None:
    for cmd in ("firefox-esr", "firefox"):
        try:
            subprocess.Popen([cmd, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            continue
    webbrowser.open(url)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true", help="Only serve; don't open Firefox")
    args = parser.parse_args()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    url = f"http://127.0.0.1:{PORT}/browser-cam-test.html?capture=1"
    print(f"serving {TESTS} on :{PORT}")
    if not args.no_browser:
        open_firefox(url)
        print(f"opened {url}")

    deadline = time.monotonic() + 90.0
    while time.monotonic() < deadline:
        if SHOT.exists() and SHOT.stat().st_size > 10000:
            print(f"done: {SHOT} ({SHOT.stat().st_size} bytes)")
            server.shutdown()
            return 0
        time.sleep(0.5)

    print("timeout: no frame saved (camera blocked or page failed)", file=sys.stderr)
    server.shutdown()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
