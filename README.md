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
- `engine.py` — Background capture/tracking loop, demand-driven JPEG encoding (zero encoding when no browser is viewing), and SSH console logging
- `server.py` — Zero-dependency `ThreadingHTTPServer` serving the offline HTML UI, `/stream.mjpg`, SSE telemetry (`/api/events`), and JSON/CSV API
- `__main__.py` — CLI entry point and graceful signal handling

## Quick Start (Raspberry Pi OS / Debian)

### 1. Install (once, with internet access)

```bash
git clone https://github.com/ChrnyaevEK/bittracker.git
cd bittracker
chmod +x install.sh start.sh stop.sh
./install.sh
```

`install.sh` installs precompiled Linux packages via `apt` (`python3`, `python3-opencv`, `python3-numpy`, and `python3-picamera2`). After installation, **no internet connection is needed**.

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

## Key CLI Flags & Tuning

Pass flags to `./start.sh` or copy `config.env.example` to `config.env`:

| Flag | Default | Description |
|---|---|---|
| `--width` / `--height` | `640` / `480` | Base capture resolution |
| `--fps` | `30` | Target camera capture FPS (`1..120`, live-tunable; automatically selects IMX708 `1536×864` 120 fps mode above 56 fps) |
| `--no-video` | off | Disable MJPEG video/JPEG encoding and stream trace-only SSE at max camera rate |
| `--stream-fps` | `20` | Max MJPEG browser preview FPS |
| `--settings-file` | `settings.json` | JSON file used by **Save** to persist settings across restarts |
| `--zoom` | `1.0` | Direct ISP `ScalerCrop` zoom (`1.0..8.0`) — shrinks output & CV/JPEG work to boost FPS |
| `--pan-x` / `--pan-y` | `0.5` / `0.5` | Normalized crop center (`0.0..1.0`) when `--zoom > 1.0` |
| `--polarity` | `bright` | `bright`, `dark`, or `auto` |
| `--thresh-mode` | `adaptive` | `adaptive` (robust to uneven light) or `fixed` |
| `--adaptive-c` | `18` | Sensitivity offset for adaptive threshold |
| `--fixed-threshold` | `200` | Intensity threshold (`0..255`) for `fixed` mode |
| `--detect-scale` | `1.0` | Downscale factor (`0.25..1.0`) for faster detection on slower Pis |
| `--blur` | `3` | Gaussian blur kernel: `0` (off), `3`, or `5` (use `0` for 1–3 px targets) |
| `--min-diameter` / `--max-diameter` | `4` / `80` | Accepted circle diameter range in pixels (down to `1`) |
| `--target-diameter-mm` | `0` | Actual target diameter in mm to compute live `mm/px` scale and `±mm` precision (`0` disables) |
| `--no-shape-filter` | off | Disable circularity/aspect/extent/solidity gates for tiny 1–3 px dots |
| `--min-circularity` | `0.50` | Minimum `4π·area/perimeter²` score |
| `--no-kalman` | off | Disable Kalman smoothing filter (raw sub-pixel coordinates) |
| `--max-targets` | `16` | Maximum concurrent targets (`1..64`) |
| `--min-confirm` | `2` | Consecutive detections required before confirming & drawing a track |
| `--max-miss` | `6` | Frames to predict through brief occlusions before ending a track |
| `--max-jump` | `150` | Max frame-to-frame distance (px) for track association |
| `--af-mode` | `continuous` | Camera Module 3 autofocus: `continuous`, `auto`, or `manual` |
| `--af-range` | `full` | Autofocus range: `full`, `macro` (close-up), or `normal` |
| `--lens-position` | `0.0` | Manual focus in diopters (`1/m`, e.g. `10.0` ≈ 10 cm) when `--af-mode manual` |
| `--trace-width` | `2` | Drawn trail thickness in pixels (`1..10`; `1` = sharp single-pixel line) |
| `--trace-min-step` | `0.75` | Min movement (px) before recording a new trail point (`0` = every move) |
| `--no-target-symbol` | off | Hide the target circle/crosshair and draw only a 1×1 px dot at the center |
| `--no-labels` | off | Hide `#ID` and coordinate text on the video overlay |
| `--log-interval` | `1.0` | Seconds between console summary lines (`0` disables) |

## Optional: Auto-Start on Boot (systemd)

```bash
sudo cp systemd/bittracker.service.example /etc/systemd/system/bittracker.service
sudo systemctl daemon-reload
sudo systemctl enable --now bittracker
journalctl -u bittracker -f
```

## HTTP Endpoints

- `GET /` — Offline pure HTML UI (reloading clears persistent trails and restarts tracking cleanly)
- `GET /frame.jpg` — Single-frame JPEG long-poll (`?after=<seq>`) returning `X-Frame-Seq` (used by the web UI to prevent browser MJPEG freezes)
- `GET /stream.mjpg` — Live MJPEG stream with persistent trails and active target markers (kept for external viewers)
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