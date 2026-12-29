#!/usr/bin/env bash
set -euo pipefail

# bittracker installer for Raspberry Pi OS / Debian / Ubuntu Linux.
# Run once while connected to the internet. After installation, no internet is required.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> bittracker Linux / Raspberry Pi installer"

if ! command -v apt-get >/dev/null 2>&1; then
  echo "ERROR: This script requires apt-get (Raspberry Pi OS / Debian / Ubuntu)." >&2
  exit 1
fi

echo "==> Updating package index..."
sudo apt-get update -y

echo "==> Installing Python 3, OpenCV, NumPy, and V4L2 utilities..."
sudo apt-get install -y --no-install-recommends \
  python3 \
  python3-opencv \
  python3-numpy \
  v4l-utils

# Install native Raspberry Pi CSI camera support if available in apt repositories.
if apt-cache show python3-picamera2 >/dev/null 2>&1; then
  echo "==> Installing python3-picamera2 (native Raspberry Pi CSI camera support)..."
  sudo apt-get install -y --no-install-recommends python3-picamera2
else
  echo "==> python3-picamera2 not found in apt repos (skipping; USB V4L2 cameras will still work)."
fi

# Ensure current user can access camera devices.
if getent group video >/dev/null 2>&1; then
  if ! id -nG "$USER" | tr ' ' '\n' | grep -qx video; then
    echo "==> Adding user '$USER' to 'video' group (log out and back in to apply)..."
    sudo usermod -aG video "$USER"
  fi
fi

# Make launch and stop scripts executable.
chmod +x "$SCRIPT_DIR/start.sh" "$SCRIPT_DIR/stop.sh" "$SCRIPT_DIR/install.sh"

# Create local config.env only if user doesn't have one yet.
if [ ! -f "$SCRIPT_DIR/config.env" ] && [ -f "$SCRIPT_DIR/config.env.example" ]; then
  echo "==> Note: copy config.env.example to config.env if you want persistent custom settings."
fi

echo "==> Verifying Python dependencies..."
python3 - <<'PY'
import sys
import cv2
import numpy as np
print(f"Python  : {sys.version.split()[0]}")
print(f"OpenCV  : {cv2.__version__}")
print(f"NumPy   : {np.__version__}")
try:
    import picamera2  # noqa: F401
    print("Picamera2: installed")
except ImportError:
    print("Picamera2: not installed (V4L2 USB mode available)")
PY

echo "==> Detecting connected cameras..."
if command -v rpicam-hello >/dev/null 2>&1; then
  rpicam-hello --list-cameras 2>/dev/null || true
elif command -v libcamera-hello >/dev/null 2>&1; then
  libcamera-hello --list-cameras 2>/dev/null || true
fi
if ls /dev/video* >/dev/null 2>&1; then
  v4l2-ctl --list-devices 2>/dev/null || ls -l /dev/video*
else
  echo "No /dev/video* devices currently listed."
fi

echo ""
echo "==> Installation complete!"
echo "Start bittracker with:  ./start.sh"
echo "Test without camera:    ./start.sh --source synthetic"
