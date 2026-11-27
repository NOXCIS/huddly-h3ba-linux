#!/bin/bash
# Install H3BA support: bind USB ID 2bd9:ba5e to the in-kernel lan78xx driver,
# set up stable networking, and prepare the virtual camera stack.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$DIR")"
RUST_DIR="$ROOT/rust"

if [[ $EUID -ne 0 ]]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

echo "Loading lan78xx kernel module..."
modprobe lan78xx

echo "Registering Huddly H3BA USB ID 2bd9:ba5e..."
if [[ -w /sys/bus/usb/drivers/lan78xx/new_id ]]; then
  echo 2bd9 ba5e > /sys/bus/usb/drivers/lan78xx/new_id
else
  echo "Warning: lan78xx new_id not writable" >&2
fi

install -Dm644 "$DIR/huddly-h3ba.conf" /etc/modprobe.d/huddly-h3ba.conf
install -Dm644 "$DIR/99-huddly-h3ba.rules" /etc/udev/rules.d/99-huddly-h3ba.rules
install -Dm644 "$DIR/80-huddly-h3ba.network" /etc/systemd/network/80-huddly-h3ba.network
install -Dm644 "$DIR/v4l2loopback-huddly.conf" /etc/modprobe.d/v4l2loopback-huddly.conf
install -Dm644 "$DIR/huddly-v4l2loopback.conf" /etc/modules-load.d/huddly-v4l2loopback.conf
echo "Loading v4l2loopback kernel module..."
modprobe v4l2loopback || \
  echo "Warning: v4l2loopback not loaded (install v4l2loopback-dkms first)" >&2
udevadm control --reload-rules
udevadm trigger

echo "Building usb_f_uvcbulk (bulk UVC gadget for the virtual camera) via DKMS..."
SRC="$DIR/uvc-bulk"
if [[ -d "$SRC" ]]; then
  rm -rf /usr/src/huddly-uvcbulk-0.1
  cp -a "$SRC" /usr/src/huddly-uvcbulk-0.1
  make -C /usr/src/huddly-uvcbulk-0.1 clean >/dev/null 2>&1 || true
  dkms add -m huddly-uvcbulk -v 0.1 2>/dev/null || true
  # --force keeps the installed module in sync with the vendored sources
  # on every install run (kernel upgrades rebuild via DKMS AUTOINSTALL).
  if dkms build -m huddly-uvcbulk -v 0.1 -k "$(uname -r)" --force && \
     dkms install -m huddly-uvcbulk -v 0.1 -k "$(uname -r)" --force; then
    echo "usb_f_uvcbulk installed for $(uname -r)"
    modprobe usb_f_uvcbulk 2>/dev/null || true
  else
    echo "Warning: usb_f_uvcbulk DKMS build failed — virtual UVC gadget unavailable" >&2
  fi
else
  echo "Warning: $SRC missing — skipping virtual UVC gadget" >&2
fi

echo "Building huddly-agent (Rust userspace)..."
LIB_DIR=/usr/local/lib/huddly-h3ba
install -d "$LIB_DIR"
export PATH="${HOME}/.cargo/bin:${PATH}"
if [[ ! -x "$RUST_DIR/target/release/huddly-agent" ]]; then
  if ! command -v cargo >/dev/null 2>&1; then
    echo "Error: cargo not found. Install Rust or run driver/bootstrap-h3ba.sh" >&2
    exit 1
  fi
  (cd "$RUST_DIR" && cargo build --release)
fi
install -Dm755 "$RUST_DIR/target/release/huddly-agent" "$LIB_DIR/huddly-agent"
ln -sfn huddly-agent "$LIB_DIR/h3ba-relay"
ln -sfn huddly-agent "$LIB_DIR/huddly-uvc-feed"
ln -sfn huddly-agent "$LIB_DIR/h3ba-discover"
ln -sfn huddly-agent "$LIB_DIR/h3ba-stream"
install -Dm644 "$ROOT/README.md" "$LIB_DIR/README.md"

echo "Installing plug-and-play relay service..."
install -Dm644 "$DIR/h3ba-relay.service" /etc/systemd/system/h3ba-relay.service
systemctl daemon-reload
systemctl enable --now h3ba-relay.service 2>/dev/null || \
  echo "Note: enable the relay later with: systemctl enable --now h3ba-relay"

echo "Installing virtual UVC gadget service..."
install -Dm755 "$DIR/huddly-uvc-gadget.sh" "$LIB_DIR/"
install -Dm644 "$DIR/huddly-uvc-gadget.service" \
  /etc/systemd/system/huddly-uvc-gadget.service
systemctl daemon-reload
systemctl enable --now huddly-uvc-gadget.service 2>/dev/null || \
  echo "Note: enable the gadget later with: systemctl enable --now huddly-uvc-gadget"

if systemctl is-active --quiet NetworkManager; then
  install -Dm600 "$DIR/huddly-h3ba.nmconnection" \
    /etc/NetworkManager/system-connections/huddly-h3ba.nmconnection
  nmcli connection reload
  nmcli connection up huddly-h3ba 2>/dev/null || \
    echo "Note: 'huddly0' name applies after re-plug/reboot; keeping current config." >&2
else
  systemctl restart systemd-networkd 2>/dev/null || true
fi

sleep 2
echo ""
echo "=== USB ==="
lsusb -d 2bd9:ba5e || echo "H3BA not connected"
echo ""
echo "=== Network interfaces ==="
ip -br link | grep -E 'huddly|lan|enx' || ip -br link
echo ""

IFACE=""
for candidate in huddly0 $(ls /sys/class/net | grep '^enx' 2>/dev/null || true); do
  if [[ "$(cat "/sys/class/net/$candidate/device/../idVendor" 2>/dev/null)" == "2bd9" ]]; then
    IFACE="$candidate"
    break
  fi
done
if [[ -n "$IFACE" ]]; then
  echo "H3BA interface: $IFACE"
  ip -4 addr show dev "$IFACE" | grep inet || \
    echo "No IPv4 yet — will get 169.254.1.1/16 via NM/networkd (or after re-plug)."
else
  echo "H3BA interface not found yet."
fi

echo ""
echo "=== Virtual camera (v4l2loopback) ==="
if lsmod | grep -q '^v4l2loopback'; then
  echo "v4l2loopback loaded: $(ls /sys/class/video4linux/ 2>/dev/null | tr '\n' ' ')"
elif [[ -f "/lib/modules/$(uname -r)/updates/dkms/v4l2loopback.ko" ]]; then
  echo "Module built but not loaded. If Secure Boot is on:"
  echo "  sudo mokutil --import /var/lib/dkms/mok.pub && sudo reboot"
else
  echo "Not loaded. Build v4l2loopback with card_label=\"Huddly L1\" and exclusive_caps=1."
fi

echo ""
systemctl is-active --quiet h3ba-relay.service && \
  echo "Relay service: active (camera appears as \"Huddly L1\" webcam automatically)" || \
  echo "Relay service: inactive — start with: systemctl enable --now h3ba-relay"
echo ""
systemctl is-active --quiet huddly-uvc-gadget.service && \
  echo "Virtual UVC gadget: active (camera also enumerates as USB device 2bd9:ba60 in lsusb)" || \
  echo "Virtual UVC gadget: inactive — start with: systemctl enable --now huddly-uvc-gadget"
echo ""
echo "Plug-and-play: with the relay service + loopback module in place, plugging"
echo "in the H3BA makes the camera appear as a normal USB webcam (Huddly L1)."
echo ""
echo "Manual tools (optional):"
echo "  tests/rtsp-browser-view.py     # browser view (consumer of relay MJPEG)"
echo "  tests/cam-sanity.py            # V4L2 device test"
