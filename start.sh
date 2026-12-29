#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PYTHON="python3"
if [ -x "$SCRIPT_DIR/.venv/bin/python3" ]; then
  PYTHON="$SCRIPT_DIR/.venv/bin/python3"
fi

# Verify runtime dependencies exist before starting.
if ! "$PYTHON" -c "import cv2, numpy" >/dev/null 2>&1; then
  echo "ERROR: Required packages (python3-opencv, python3-numpy) are missing." >&2
  echo "Run ./install.sh first while connected to the internet." >&2
  exit 1
fi

# Run unbuffered (-u) so tracking logs stream immediately to the SSH console.
exec "$PYTHON" -u -m bittracker
