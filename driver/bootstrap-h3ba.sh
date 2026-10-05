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
  v4l2loopback-dkms v4l-utils ffmpeg python3-pil usbutils

exec "$DIR/install-h3ba.sh"
