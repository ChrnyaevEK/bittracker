#!/usr/bin/env bash
set -euo pipefail

# Stop any running bittracker instance (systemd service or foreground/background process).

STOPPED_ANY=0

# 1. Stop systemd service if active.
if command -v systemctl >/dev/null 2>&1; then
  if systemctl is-active --quiet bittracker 2>/dev/null; then
    echo "==> Stopping bittracker systemd service..."
    sudo systemctl stop bittracker
    STOPPED_ANY=1
  fi
fi

# 2. Stop matching Python processes started via start.sh or python3 -m bittracker.
PATTERN='python3.*-m bittracker'
PIDS="$(pgrep -f "$PATTERN" || true)"

if [ -n "$PIDS" ]; then
  echo "==> Stopping bittracker (PID: $(echo "$PIDS" | tr '\n' ' '))..."
  # Send SIGTERM for graceful camera + HTTP shutdown.
  for pid in $PIDS; do
    kill -TERM "$pid" 2>/dev/null || true
  done

  # Wait up to 5 seconds for clean exit.
  for _ in $(seq 1 25); do
    ALIVE=""
    for pid in $PIDS; do
      if kill -0 "$pid" 2>/dev/null; then
        ALIVE="$ALIVE $pid"
      fi
    done
    if [ -z "$ALIVE" ]; then
      break
    fi
    sleep 0.2
  done

  # Force-kill only if still running after timeout.
  for pid in $PIDS; do
    if kill -0 "$pid" 2>/dev/null; then
      echo "==> Process $pid did not exit in time — forcing stop (SIGKILL)..."
      kill -KILL "$pid" 2>/dev/null || true
    fi
  done
  STOPPED_ANY=1
fi

if [ "$STOPPED_ANY" -eq 1 ]; then
  echo "==> bittracker stopped."
else
  echo "==> bittracker is not running."
fi
