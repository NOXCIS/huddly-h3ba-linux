#!/bin/bash
# Open browser-cam-test.html in real Firefox — NOT Cursor's preview (port 46187).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT=8765
URL="http://127.0.0.1:${PORT}/browser-cam-test.html"

die() { echo "error: $*" >&2; exit 1; }

need() { command -v "$1" >/dev/null || die "missing $1"; }

need python3
need firefox-esr || need firefox

# H3BA loopback needs the relay feeding /dev/video10
if ! systemctl is-active --quiet h3ba-relay; then
  echo "Starting h3ba-relay (RTSP -> /dev/video10)…"
  sudo systemctl start h3ba-relay || die "h3ba-relay failed — is the H3BA plugged in?"
  sleep 2
fi

# Stale Firefox tabs keep /dev/video* open after a failed getUserMedia and break
# every subsequent attempt (0 cams in enumerateDevices, NotFoundError).
stuck=0
for dev in /dev/video0 /dev/video10; do
  if [[ -e "$dev" ]] && fuser -s "$dev" 2>/dev/null; then
  holders="$(fuser "$dev" 2>/dev/null | awk 'NR>1{print $2}' | sort -u | tr '\n' ' ')"
  if [[ "$holders" == *firefox* ]]; then
    echo "WARNING: Firefox holds $dev ($holders) — close ALL Firefox tabs/windows first."
    echo "  A stuck tab causes: enumerateDevices 0 cams + NotFoundError forever."
    stuck=1
  fi
done
if (( stuck )); then
  echo "  Killing stuck Firefox…"
  killall firefox-esr firefox 2>/dev/null || true
  sleep 1
fi

cd "$ROOT/tests"
if ss -tln | grep -q ":${PORT} "; then
  echo "HTTP server already on :${PORT}"
else
  echo "Starting http.server on :${PORT}…"
  python3 -m http.server "$PORT" >/tmp/huddly-cam-test-http.log 2>&1 &
  echo $! > /tmp/huddly-cam-test-http.pid
  sleep 0.5
fi

echo "Opening: $URL"
echo "(Do NOT use Cursor's Simple Browser / localhost:46187 — it cannot access cameras.)"
exec firefox-esr "$URL" 2>/dev/null || exec firefox "$URL"
