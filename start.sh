#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Load optional local configuration overrides (created from config.env.example).
if [ -f "$SCRIPT_DIR/config.env" ]; then
  set -a
  # shellcheck disable=SC1091
  source "$SCRIPT_DIR/config.env"
  set +a
fi

# Verify runtime dependencies exist before starting.
if ! python3 -c "import cv2, numpy" >/dev/null 2>&1; then
  echo "ERROR: Required packages (python3-opencv, python3-numpy) are missing." >&2
  echo "Run ./install.sh first while connected to the internet." >&2
  exit 1
fi

# Run unbuffered (-u) so tracking logs stream immediately to the SSH console.
exec python3 -u -m bittracker "$@"
