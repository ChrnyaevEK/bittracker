# bittracker

Lightweight, offline-capable real-time **multi-target** circular tracker for Raspberry Pi.

Detects and tracks every matching circular target in view (tuned for ~10×10 px targets whose apparent size may grow or shrink during motion), draws each target's movement trail in a distinct color onto the live video stream, and **keeps all drawn trails on screen until the page is reloaded** (or **Clear Tracks** is clicked).

Includes a built-in **Simulation** camera mode (a 10×10 circle moving randomly) so the full UI and tracking pipeline can be tested without hardware attached.

## Architecture

Modular, single-responsibility packages inside `bittracker/`:

- **`bittracker/core/`**
  - `config.py` — Thread-safe `TrackerConfig` / `LiveConfig`, validation, bounds clamping, and named profile storage (`configs/*.json` with protected `default` profile)
  - `media.py` — Local video file storage (`videos/` and `videos/results/`), safe upload/download helpers, and raw `VideoRecorder`
- **`bittracker/tracking/`**
  - `scoring.py` — Pure-Python geometric circle metrics (`circularity`, `aspect_ratio`, `extent`, `solidity`), scoring, and overlap deduplication
  - `detector.py` — OpenCV classical circle detector (adaptive/fixed threshold, bright/dark/auto polarity, sub-pixel intensity-weighted centroid, optional downscaling)
  - `association.py` — Pure-Python multi-target `TrackManager` (gated cost matching, stable `#ID` assignment, color palette, `min_confirm_frames` noise filtering, track lifecycle)
  - `renderer.py` — Persistent O(1) BGR trail layer + mask composited onto the video stream
  - `tracker.py` — Thread-safe `MultiTargetTracker` composing detector, association manager, and persistent renderer
  - **`filters/`**
    - `kalman.py` — Pure-Python 2D constant-velocity Kalman filter (`[x, y, vx, vy]`)
    - `motion.py` — Pure-Python 2D motion filter (`off`, `lowpass`, `highpass`, `bandpass`)
- **`bittracker/runtime/`**
  - `camera.py` — Native Raspberry Pi Camera Module 3 (`IMX708`) backend via `Picamera2` (`YUV420` zero-copy Y-plane, autofocus/lock, hardware ISP `ScalerCrop`)
  - `sim_camera.py` — Pure-Python simulation backend (`SimulatedTarget`, `SimCameraBackend`) with a 10×10 moving circular target and zoom/pan crop support
  - `engine.py` — Background capture/tracking loop, live recording, offline video analysis, demand-driven WebRTC/JPEG encoding, and console logging
- **`bittracker/web/`**
  - `webrtc.py` — In-process `aiortc` WebRTC UDP video streamer (offline host-only ICE, zero-backlog latest-frame delivery)
  - `server.py` — Zero-dependency `ThreadingHTTPServer` serving the offline web UI, static assets, WebRTC signaling, `/frame.jpg` fallback, SSE events, and JSON/video API
- **`bittracker/__main__.py`** — Application entry point and graceful signal handling
- **`preview_server.py`** — Dependency-free local preview server running the **Simulation** camera and pure-Python `TrackManager`

Frontend (`static/`):

- `index.html`, `styles.css` — Offline pure HTML/CSS light UI (white + deep forest green)
- `js/app.js` — App initialization, tabs, SSE/status updates, and control bindings
- `js/state.js` — Shared DOM map, app state, and fetch helpers
- `js/stream.js` — WebRTC stream, `/frame.jpg` fallback loop, and trace-only rendering
- `js/configs.js` — Config profile CRUD (`default` + custom profiles) and live UI syncing
- `js/files.js` — Source mode switching (`live` / `sim` / `file`), upload, recording, and offline analysis controls
- `js/draw.js` — Local freehand drawing canvas overlay
- `js/levels.js` — Transparent-rail draggable 1 px alternating white/black X & Y level bars
- `js/grid.js` — Pixel-aligned viewport reference grid overlay

## Quick Start

### Raspberry Pi OS / Debian

#### 1. Install (once, with internet access)

```bash
git clone https://github.com/ChrnyaevEK/bittracker.git
cd bittracker
chmod +x install.sh start.sh stop.sh
./install.sh
```

`install.sh` installs `python3`, `python3-opencv`, `python3-numpy`, `python3-picamera2`, and `aiortc` (inside a local `.venv` with `--system-site-packages` so system packages stay clean). After installation, **no internet connection is needed**.

#### 2. Run (offline over SSH)

```bash
./start.sh
```

To stop it cleanly:

```bash
./stop.sh
```

#### 3. Monitor in Browser

- **Local LAN:** `http://<raspberry-pi-ip>:8080`
- **SSH tunnel:**
  ```bash
  ssh -L 8080:127.0.0.1:8080 pi@<raspberry-pi-ip>
  ```
  Then open `http://127.0.0.1:8080`.

### Local Simulation Preview (no camera or OpenCV required)

```bash
python3 preview_server.py
```

Serves the web UI with the built-in 10×10 moving simulation target on `http://127.0.0.1:3000` (configurable via `PORT` environment variable).

## Controls, Profiles & Overlays

All tracker settings are organized into four right-side tabs:

- **Source** — Switch between **Live camera**, **Simulation**, and **Video file**; upload clips, run/stop offline analysis, and download or delete source/result videos.
- **Detect** — Polarity (`bright` / `dark` / `auto`), adaptive or fixed thresholding, blur, detect scale, morphology order/kernel/iterations, min/max diameter, target Ø calibration (mm), contrast, and circularity.
- **Track** — Association limits (`max_targets`, `max_jump_px`, `min_confirm_frames`, `max_miss_frames`), **Kalman filter**, **Shape filter**, **Motion filter** (`off` / `lowpass` / `highpass` / `bandpass` with low/high Hz cutoffs), trail width, min step, target symbol, and labels.
- **Camera** — Video stream toggle, `raw` vs. `processed` view mode, capture/preview FPS, JPEG quality, hardware ISP zoom & pan crop, autofocus mode (`continuous` / `auto` / `manual`), lens position, refocus, and focus lock.

### Profiles (panel footer)

- A protected `default` profile always exists and cannot be deleted.
- Select a single active profile from the dropdown.
- Enter a name and click **New** to create a profile from the current settings.
- Click **Save** to persist current settings to the selected profile (and `settings.json`).
- Click **Delete** to remove the selected non-default profile.
- Click **Clear Tracks** to clear drawn trails and reset track IDs.

### Viewport Overlays

- **Level bars** — Transparent floating rails along the video edges (consuming zero video space) with **+X** (bottom-left) and **+Y** (top-right) buttons to add 1 px alternating white/black guide bars, drag/arrow-key handles along the bottom/right edges, and **−** remove buttons on the opposite edges. Empty rail areas pass pointer events straight through for drawing.
- **Reference Grid** — Bottom bar **Grid** selector persisted in `localStorage`: **Off**, **Thirds (3×3)**, **Grid 4×4**, **Grid 8×8**, **Crosshair**, **Reticle**, and **Diagonals**, rendered with high-contrast dual strokes aligned strictly to the active video frame.
- **Freehand Drawing** — Quick color swatches, custom color picker, brush width, and **Clear Drawing** in the bottom bar.

## Optional: Auto-Start on Boot (systemd)

```bash
sudo cp systemd/bittracker.service.example /etc/systemd/system/bittracker.service
sudo systemctl daemon-reload
sudo systemctl enable --now bittracker
journalctl -u bittracker -f
```

## HTTP Endpoints

- `GET /` — Offline web UI (reloading clears persistent trails)
- `GET /static/*` — Static CSS and ES module JavaScript assets
- `POST /api/webrtc/offer` — Offline LAN WebRTC signaling (`aiortc` UDP video stream with automatic `/frame.jpg` fallback)
- `GET /frame.jpg` — Single-frame JPEG/PNG long-poll (`?after=<seq>`) returning `X-Frame-Seq`
- `GET /stream.mjpg` — Live MJPEG stream for external viewers
- `GET /api/status` — Current tracker status snapshot
- `GET /api/events` — Server-Sent Events stream (live telemetry and trace segments when `video_enabled=false`)
- `GET /api/config` / `POST /api/config` — Read or live-update tracking parameters
- `POST /api/save-settings` — Save current live settings to `settings.json` (and active profile)
- `GET /api/configs` — List saved profiles and active profile name
- `POST /api/configs/save` — Save current settings to a profile (`{"name": "..."}`)
- `POST /api/configs/select` — Select and load a saved profile (`{"name": "..."}`)
- `POST /api/configs/delete` — Delete a non-default profile (`{"name": "..."}`)
- `POST /api/clear-trace` — Clear drawn trails (optionally reset track IDs)
- `POST /api/reset-tracks` — Reset active track IDs while keeping already-drawn trails
- `POST /api/autofocus` — Trigger an immediate autofocus scan (Camera Module 3)
- `POST /api/focus-lock` — Lock or unlock manual focus (`{"locked": true|false}`)
- `GET /api/videos` — List local source videos and analyzed results plus source/recording/analysis state
- `POST /api/videos/upload?name=<filename>` — Upload a video file into `videos/`
- `GET /api/videos/download?kind=source|result&name=<filename>` — Download a source or analyzed result video
- `POST /api/videos/delete` — Delete a source or result video (`{"name": "...", "kind": "source"|"result"}`)
- `POST /api/source` — Switch between `live`, `sim`, and `file` (`{"mode": "live"|"sim"|"file", "name": "..."}`)
- `POST /api/record/start` / `POST /api/record/stop` — Start or stop recording raw video
- `POST /api/analyze/start` / `POST /api/analyze/stop` — Run or stop offline frame-by-frame video analysis
- `GET /api/health` — Health check

## Unit Tests

Pure-Python test suite (no OpenCV required):

```bash
python3 -m unittest discover -s tests -v
```

Test modules:

- `tests/test_config.py` — Config validation, bounds clamping, crop math, sensor mode selection, and profile CRUD
- `tests/test_media.py` — Filename sanitization, path traversal protection, and upload/list/delete round-trips
- `tests/test_tracking.py` — Circle scoring, Kalman filter, motion filter (`off`/`lowpass`/`highpass`/`bandpass`), and multi-target association
- `tests/test_sim_camera.py` — 10×10 simulation target motion bounds and zoom/crop backend interface
- `tests/test_server.py` — HTTP server behavior and offline UI serving

## License

MIT License. See [LICENSE](LICENSE).