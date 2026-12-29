# bittracker

Lightweight, offline-capable real-time **multi-target** circular tracker for Raspberry Pi.

Detects and tracks every matching circular target in view (tuned for ~10×10 px targets whose apparent size may grow or shrink during motion), draws each target's movement trail in a distinct color onto the live video stream, and **keeps all drawn trails on screen until the page is reloaded** (or **Clear Tracks** is clicked).

## Architecture

Clean, single-responsibility modules inside `bittracker/`:

- `config.py` — Thread-safe `TrackerConfig` / `LiveConfig` with validation and bounds clamping
- `camera.py` — Native Raspberry Pi Camera Module 3 (`IMX708`) backend via `Picamera2` (`YUV420` zero-copy Y-plane, autofocus/lock, hardware ISP `ScalerCrop`)
- `scoring.py` — Pure-Python geometric circle metrics (`circularity`, `aspect_ratio`, `extent`, `solidity`), scoring, and overlap deduplication
- `detector.py` — OpenCV classical circle detector (adaptive/fixed threshold, bright/dark/auto polarity, sub-pixel intensity-weighted centroid, optional downscaling)
- `kalman.py` — Lightweight pure-Python 2D constant-velocity Kalman filter (`[x, y, vx, vy]`)
- `association.py` — Pure-Python multi-target `TrackManager` (gated cost matching, stable `#ID` assignment, color palette, `min_confirm_frames` noise filtering, track lifecycle)
- `renderer.py` — Persistent O(1) BGR trail layer + mask composited onto the MJPEG stream (constant render cost regardless of how many points have been drawn)
- `tracker.py` — Thread-safe `MultiTargetTracker` composing detector, association manager, and persistent renderer
- `engine.py` — Background capture/tracking loop, demand-driven WebRTC/JPEG encoding (zero encoding when no browser is viewing), and SSH console logging
- `webrtc.py` — In-process `aiortc` WebRTC UDP video streamer (offline host-only ICE, zero-backlog latest-frame delivery)
- `server.py` — Zero-dependency `ThreadingHTTPServer` serving the offline HTML UI, WebRTC signaling (`/api/webrtc/offer`), `/frame.jpg` fallback, SSE telemetry (`/api/events`), and JSON/CSV API
- `__main__.py` — Application entry point and graceful signal handling

## Quick Start (Raspberry Pi OS / Debian)

### 1. Install (once, with internet access)

```bash
git clone https://github.com/ChrnyaevEK/bittracker.git
cd bittracker
chmod +x install.sh start.sh stop.sh
./install.sh
```

`install.sh` installs `python3`, `python3-opencv`, `python3-numpy`, `python3-picamera2`, and `aiortc` (inside a local `.venv` with `--system-site-packages` so Debian Bookworm/Trixie system packages stay clean). After installation, **no internet connection is needed**.

### 2. Run (offline over SSH)

```bash
./start.sh
```

To stop it cleanly (from the same or another SSH session, or as a systemd service):

```bash
./stop.sh
```

### 3. Monitor in Browser

- **Local LAN:** `http://<raspberry-pi-ip>:8080`
- **SSH tunnel (no LAN HTTP needed):**
  ```bash
  ssh -L 8080:127.0.0.1:8080 pi@<raspberry-pi-ip>
  ```
  Then open `http://127.0.0.1:8080`.

Every confirmed target gets a stable `#ID` and color, and its drawn trail remains on the video stream even if the target leaves the frame—until you **reload the page** or click **Clear Tracks**.

## Configuration

All settings are configured live from the right-side panel in the web interface (zoom/crop, capture FPS, raw vs. postprocessed view, trace-only mode, detection thresholds, filters, target diameter calibration in mm, target symbol / 1 px center dot, trail width, and Camera Module 3 autofocus). Click **Save** in the panel to persist settings to `settings.json`, which is automatically loaded on the next start.

## Optional: Auto-Start on Boot (systemd)

```bash
sudo cp systemd/bittracker.service.example /etc/systemd/system/bittracker.service
sudo systemctl daemon-reload
sudo systemctl enable --now bittracker
journalctl -u bittracker -f
```

## HTTP Endpoints

- `GET /` — Offline pure HTML UI (reloading clears persistent trails and restarts tracking cleanly)
- `POST /api/webrtc/offer` — Offline LAN WebRTC signaling (`aiortc` UDP video stream; browser automatically falls back to `/frame.jpg` if `aiortc` is absent or UDP is blocked by an SSH tunnel)
- `GET /frame.jpg` — Single-frame JPEG long-poll (`?after=<seq>`) returning `X-Frame-Seq` (automatic HTTP fallback)
- `GET /stream.mjpg` — Live MJPEG stream (kept for external viewers)
- `GET /api/config` / `POST /api/config` — Read or live-update tracking parameters
- `POST /api/save-settings` — Save current live settings to `settings.json` (auto-loaded on restart)
- `GET /api/events` — Server-Sent Events (~10 Hz with video on; **every tracked frame at max frequency** when `video_enabled=false`, including new trail segments)
- `GET /api/trace` — Recorded trace history JSON (`?limit=N` optional)
- `GET /api/trace.csv` — Download CSV (`track_id,time_s,x_px,y_px,diameter_px`)
- `POST /api/clear-trace` — Clear drawn trails and trace history
- `POST /api/reset-tracks` — Reset active track IDs while keeping already-drawn trails
- `POST /api/autofocus` — Trigger an immediate autofocus scan (Camera Module 3)
- `POST /api/focus-lock` — Lock current autofocus lens position to manual (`{"locked": true}`) or unlock AF (`{"locked": false}`)
- `GET /api/health` — Health check

## Unit Tests

Pure-Python tests (no OpenCV required):

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT License. See [LICENSE](LICENSE).