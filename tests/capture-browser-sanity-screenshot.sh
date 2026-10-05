#!/bin/bash
# Capture what browser-cam-test.html shows in real Firefox (for visual comparison).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${ROOT}/tests/screenshots/browser_sanity_view.png"
URL="http://127.0.0.1:8765/browser-cam-test.html"
PORT=8765
MYUID=$(id -u)

export DISPLAY=:0
export XDG_RUNTIME_DIR="/run/user/${MYUID}"
export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"

need() { command -v "$1" >/dev/null || { echo "missing $1" >&2; exit 1; }; }
need firefox-esr firefox scrot xdotool

killall firefox-esr firefox 2>/dev/null || true
sleep 1

if ! ss -tln | grep -q ":${PORT} "; then
  cd "${ROOT}/tests"
  python3 -m http.server "$PORT" >/tmp/huddly-cam-test-http.log 2>&1 &
  sleep 0.5
fi

firefox-esr "$URL" &
FPID=$!

# Permission dialog → Allow (Firefox ESR camera prompt)
for _ in $(seq 1 20); do
  sleep 0.5
  WID=$(xdotool search --pid "$FPID" 2>/dev/null | head -1 || true)
  [[ -n "${WID:-}" ]] && break
done
[[ -n "${WID:-}" ]] || { echo "no firefox window" >&2; exit 1; }

xdotool windowactivate --sync "$WID"
sleep 1
# Focus Allow: Tab past camera dropdown, then activate primary button
xdotool key --delay 200 Tab Tab Return
sleep 0.5
xdotool key Return

# Wait until page title reports OK / FAIL / step
title=""
for _ in $(seq 1 30); do
  sleep 1
  title=$(xdotool getwindowname "$WID" 2>/dev/null || true)
  if [[ "$title" == OK* || "$title" == FAIL* || "$title" == *"NO VIDEO"* ]]; then
    break
  fi
done
echo "final title: ${title:-unknown}"

# Crop to Firefox window only
sleep 1
scrot -b -o "$OUT" --focus --delay 1
echo "saved: $OUT"
