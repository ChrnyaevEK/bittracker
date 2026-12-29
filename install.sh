#!/usr/bin/env bash
set -euo pipefail

# bittracker installer for Raspberry Pi OS (Camera Module 3 / IMX708).
# Run once while connected to the internet. After installation, no internet is required.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> bittracker Raspberry Pi installer"

if ! command -v apt-get >/dev/null 2>&1; then
  echo "ERROR: This script requires apt-get (Raspberry Pi OS / Debian)." >&2
  exit 1
fi

echo "==> Updating package index..."
sudo apt-get update -y

echo "==> Installing Python 3, OpenCV, NumPy, and Picamera2..."
sudo apt-get install -y --no-install-recommends \
  python3 \
  python3-opencv \
  python3-numpy \
  python3-picamera2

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
import picamera2  # noqa: F401
print(f"Python    : {sys.version.split()[0]}")
print(f"OpenCV    : {cv2.__version__}")
print(f"NumPy     : {np.__version__}")
print("Picamera2 : installed")
PY

echo "==> Detecting Raspberry Pi CSI camera..."
if command -v rpicam-hello >/dev/null 2>&1; then
  rpicam-hello --list-cameras 2>/dev/null || true
elif command -v libcamera-hello >/dev/null 2>&1; then
  libcamera-hello --list-cameras 2>/dev/null || true
fi

echo ""
echo "==> Installation complete!"
echo "Start bittracker with:  ./start.sh"
