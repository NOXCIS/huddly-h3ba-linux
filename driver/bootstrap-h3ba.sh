#!/bin/bash
# One-shot: apt deps + install-h3ba.sh. Run with: sudo ./driver/bootstrap-h3ba.sh
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y \
  dkms "linux-headers-$(uname -r)" \
  v4l2loopback-dkms v4l-utils ffmpeg usbutils \
  curl build-essential

# Rust toolchain for building huddly-agent if cargo is missing.
if ! command -v cargo >/dev/null 2>&1; then
  echo "Installing Rust toolchain (rustup)..."
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
  # shellcheck disable=SC1091
  source "$HOME/.cargo/env" 2>/dev/null || true
  export PATH="${HOME}/.cargo/bin:${PATH}"
fi

exec "$DIR/install-h3ba.sh"
