#!/usr/bin/env bash
set -euo pipefail

# bittracker installer for Raspberry Pi OS (Camera Module 3 / IMX708).
# Installs OpenCV, NumPy, Picamera2, and aiortc (WebRTC) inside a local venv
# using --system-site-packages so Debian Bookworm/Trixie PEP 668 is respected.
# Run once while connected to the internet. After installation, no internet is required.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv"

echo "==> bittracker Raspberry Pi installer"

if ! command -v apt-get >/dev/null 2>&1; then
  echo "ERROR: This script requires apt-get (Raspberry Pi OS / Debian)." >&2
  exit 1
fi

echo "==> Updating package index..."
sudo apt-get update -y

echo "==> Installing Python, OpenCV, NumPy, Picamera2, and WebRTC native libraries..."
sudo apt-get install -y --no-install-recommends \
  python3 \
  python3-dev \
  python3-venv \
  python3-pip \
  python3-opencv \
  python3-numpy \
  python3-picamera2 \
  pkg-config \
  libavformat-dev \
  libavcodec-dev \
  libavdevice-dev \
  libavutil-dev \
  libswscale-dev \
  libswresample-dev \
  libopus-dev \
  libvpx-dev \
  libsrtp2-dev

# Ensure current user can access camera devices.
if getent group video >/dev/null 2>&1; then
  if ! id -nG "$USER" | tr ' ' '\n' | grep -qx video; then
    echo "==> Adding user '$USER' to 'video' group (log out and back in to apply)..."
    sudo usermod -aG video "$USER"
  fi
fi

# Create/update local virtualenv inheriting apt-installed picamera2/cv2/numpy.
echo "==> Setting up Python virtual environment (.venv) with system site-packages..."
if [ ! -d "$VENV_DIR" ]; then
  python3 -m venv --system-site-packages "$VENV_DIR"
fi

echo "==> Installing aiortc for low-latency WebRTC video streaming..."
"$VENV_DIR/bin/pip" install --upgrade pip setuptools wheel
"$VENV_DIR/bin/pip" install aiortc

# Make launch and stop scripts executable.
chmod +x "$SCRIPT_DIR/start.sh" "$SCRIPT_DIR/stop.sh" "$SCRIPT_DIR/install.sh"

echo "==> Verifying Python dependencies..."
"$VENV_DIR/bin/python3" - <<'PY'
import sys
import cv2
import numpy as np
import picamera2  # noqa: F401
import aiortc
import av
print(f"Python    : {sys.version.split()[0]}")
print(f"OpenCV    : {cv2.__version__}")
print(f"NumPy     : {np.__version__}")
print("Picamera2 : installed")
print(f"aiortc    : {aiortc.__version__}")
print(f"PyAV      : {av.__version__}")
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
