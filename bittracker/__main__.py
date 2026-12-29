"""CLI entry point: python3 -u -m bittracker [options]."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import subprocess
import sys
import threading

from . import __version__
from .config import (
    DEFAULT_SETTINGS_FILE,
    LiveConfig,
    TrackerConfig,
    VALID_AF_MODES,
    VALID_AF_RANGES,
    VALID_POLARITIES,
    VALID_THRESH_MODES,
    load_saved_settings,
)
from .engine import TrackerEngine
from .server import create_server


def _detect_local_ips() -> list[str]:
    ips: list[str] = []
    # Works offline even without a default gateway (e.g. Wi-Fi AP / isolated LAN).
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=1.0).strip()
        for token in out.split():
            if "." in token and not token.startswith("127.") and token not in ips:
                ips.append(token)
    except Exception:
        pass
    if not ips:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.1)
            sock.connect(("10.255.255.255", 1))
            ip = sock.getsockname()[0]
            sock.close()
            if ip and not ip.startswith("127."):
                ips.append(ip)
        except Exception:
            pass
    return ips or ["127.0.0.1"]


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bittracker",
        description="Lightweight real-time multi-target circular tracker for Raspberry Pi.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    # Server
    p.add_argument("--host", default=os.getenv("BITTRACKER_HOST", "0.0.0.0"), help="Bind address (default: 0.0.0.0)")
    p.add_argument("--port", type=int, default=int(os.getenv("BITTRACKER_PORT", "8080")), help="HTTP port (default: 8080)")

    # Camera (Raspberry Pi Camera Module 3 / IMX708 via Picamera2)
    p.add_argument("--width", type=int, default=int(os.getenv("BITTRACKER_WIDTH", "640")), help="Base capture width (default: 640)")
    p.add_argument("--height", type=int, default=int(os.getenv("BITTRACKER_HEIGHT", "480")), help="Base capture height (default: 480)")
    p.add_argument("--fps", type=int, default=int(os.getenv("BITTRACKER_FPS", "30")), help="Target capture FPS (default: 30)")
    p.add_argument("--no-video", action="store_true", default=os.getenv("BITTRACKER_VIDEO_ENABLED", "1") == "0", help="Disable MJPEG video and stream trace-only SSE at max frequency")
    p.add_argument("--stream-fps", type=int, default=int(os.getenv("BITTRACKER_STREAM_FPS", "20")), help="Max MJPEG stream FPS (default: 20)")
    p.add_argument("--jpeg-quality", type=int, default=int(os.getenv("BITTRACKER_JPEG_QUALITY", "75")), help="MJPEG quality 25..95 (default: 75)")
    p.add_argument("--settings-file", default=os.getenv("BITTRACKER_SETTINGS_FILE", DEFAULT_SETTINGS_FILE), help="Path for saved settings JSON (default: settings.json)")
    p.add_argument("--flip-h", action="store_true", default=os.getenv("BITTRACKER_FLIP_H", "0") == "1", help="Mirror camera horizontally")
    p.add_argument("--flip-v", action="store_true", default=os.getenv("BITTRACKER_FLIP_V", "0") == "1", help="Flip camera vertically")
    p.add_argument("--zoom", type=float, default=float(os.getenv("BITTRACKER_ZOOM", "1.0")), help="Hardware ISP ScalerCrop zoom 1.0..8.0 (default: 1.0)")
    p.add_argument("--pan-x", type=float, default=float(os.getenv("BITTRACKER_PAN_X", "0.5")), help="Horizontal crop center 0.0..1.0 (default: 0.5)")
    p.add_argument("--pan-y", type=float, default=float(os.getenv("BITTRACKER_PAN_Y", "0.5")), help="Vertical crop center 0.0..1.0 (default: 0.5)")
    p.add_argument(
        "--af-mode",
        choices=VALID_AF_MODES,
        default=os.getenv("BITTRACKER_AF_MODE", "continuous"),
        help="Camera Module 3 autofocus mode (default: continuous)",
    )
    p.add_argument(
        "--af-range",
        choices=VALID_AF_RANGES,
        default=os.getenv("BITTRACKER_AF_RANGE", "full"),
        help="Autofocus search range: full, macro, or normal (default: full)",
    )
    p.add_argument(
        "--lens-position",
        type=float,
        default=float(os.getenv("BITTRACKER_LENS_POSITION", "0.0")),
        help="Manual focus in diopters 0..15 (1/meters), used when --af-mode manual (default: 0.0)",
    )

    # Detection
    p.add_argument(
        "--polarity",
        choices=VALID_POLARITIES,
        default=os.getenv("BITTRACKER_POLARITY", "bright"),
        help="Target contrast relative to background (default: bright)",
    )
    p.add_argument(
        "--thresh-mode",
        choices=VALID_THRESH_MODES,
        default=os.getenv("BITTRACKER_THRESH_MODE", "adaptive"),
        help="Thresholding method (default: adaptive)",
    )
    p.add_argument("--adaptive-c", type=int, default=int(os.getenv("BITTRACKER_ADAPTIVE_C", "18")), help="Adaptive threshold offset (default: 18)")
    p.add_argument("--adaptive-block", type=int, default=int(os.getenv("BITTRACKER_ADAPTIVE_BLOCK", "31")), help="Adaptive window size, odd (default: 31)")
    p.add_argument("--fixed-threshold", type=int, default=int(os.getenv("BITTRACKER_FIXED_THRESHOLD", "200")), help="Fixed threshold 0..255 (default: 200)")
    p.add_argument("--detect-scale", type=float, default=float(os.getenv("BITTRACKER_DETECT_SCALE", "1.0")), help="Detection downscale 0.25..1.0 for speed (default: 1.0)")
    p.add_argument("--blur", type=int, choices=(0, 3, 5), default=int(os.getenv("BITTRACKER_BLUR_KSIZE", "3")), help="Gaussian blur kernel: 0 (off), 3, or 5 (default: 3)")
    p.add_argument("--min-diameter", type=float, default=float(os.getenv("BITTRACKER_MIN_DIAMETER", "4")), help="Minimum target diameter px, down to 1 (default: 4)")
    p.add_argument("--max-diameter", type=float, default=float(os.getenv("BITTRACKER_MAX_DIAMETER", "80")), help="Maximum target diameter px (default: 80)")
    p.add_argument("--target-diameter-mm", type=float, default=float(os.getenv("BITTRACKER_TARGET_DIAMETER_MM", "0")), help="Actual target diameter in mm to compute mm/px and precision (0 disables)")
    p.add_argument("--no-shape-filter", action="store_true", default=os.getenv("BITTRACKER_SHAPE_FILTER", "1") == "0", help="Disable circularity/aspect/extent/solidity gates (for 1-3px targets)")
    p.add_argument("--min-circularity", type=float, default=float(os.getenv("BITTRACKER_MIN_CIRCULARITY", "0.50")), help="Minimum circularity 0..1 (default: 0.50)")
    p.add_argument("--min-contrast", type=float, default=float(os.getenv("BITTRACKER_MIN_CONTRAST", "12")), help="Minimum local contrast (default: 12)")

    # Multi-target tracking & trails
    p.add_argument("--no-kalman", action="store_true", default=os.getenv("BITTRACKER_KALMAN_ENABLED", "1") == "0", help="Disable Kalman smoothing filter (raw sub-pixel tracking)")
    p.add_argument("--max-targets", type=int, default=int(os.getenv("BITTRACKER_MAX_TARGETS", "16")), help="Maximum simultaneous targets (default: 16)")
    p.add_argument("--min-confirm", type=int, default=int(os.getenv("BITTRACKER_MIN_CONFIRM_FRAMES", "2")), help="Consecutive hits to confirm a new track (default: 2)")
    p.add_argument("--max-miss", type=int, default=int(os.getenv("BITTRACKER_MAX_MISS_FRAMES", "6")), help="Missed frames to keep predicting before closing a track (default: 6)")
    p.add_argument("--max-jump", type=float, default=float(os.getenv("BITTRACKER_MAX_JUMP_PX", "150")), help="Max px jump between frames for association (default: 150)")
    p.add_argument("--trace-width", type=int, default=int(os.getenv("BITTRACKER_TRACE_WIDTH", "2")), help="Drawn trace line width in pixels, 1..10 (default: 2)")
    p.add_argument("--trace-min-step", type=float, default=float(os.getenv("BITTRACKER_TRACE_MIN_STEP_PX", "0.75")), help="Min px move before adding a new trace point; 0 logs every move (default: 0.75)")
    p.add_argument("--no-target-symbol", action="store_true", default=os.getenv("BITTRACKER_SHOW_TARGET_SYMBOL", "1") == "0", help="Hide circle/crosshair symbol and draw only a 1px center dot")
    p.add_argument("--no-labels", action="store_true", help="Hide #ID/coordinate labels next to targets")

    # Logging
    p.add_argument("--log-interval", type=float, default=float(os.getenv("BITTRACKER_LOG_INTERVAL", "1.0")), help="Seconds between console summary logs; 0 disables (default: 1.0)")
    p.add_argument("--log-level", default=os.getenv("BITTRACKER_LOG_LEVEL", "INFO"), help="Logging level: DEBUG, INFO, WARNING, ERROR")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    level = getattr(logging, str(args.log_level).upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s  %(levelname)-5s  %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    log = logging.getLogger("bittracker")

    cfg = TrackerConfig(
        host=args.host,
        port=args.port,
        width=args.width,
        height=args.height,
        fps=args.fps,
        video_enabled=not args.no_video,
        stream_fps=args.stream_fps,
        jpeg_quality=args.jpeg_quality,
        flip_h=args.flip_h,
        flip_v=args.flip_v,
        zoom=args.zoom,
        pan_x=args.pan_x,
        pan_y=args.pan_y,
        af_mode=args.af_mode,
        af_range=args.af_range,
        lens_position=args.lens_position,
        polarity=args.polarity,
        thresh_mode=args.thresh_mode,
        adaptive_c=args.adaptive_c,
        adaptive_block_size=args.adaptive_block,
        fixed_threshold=args.fixed_threshold,
        blur_ksize=args.blur,
        detect_scale=args.detect_scale,
        shape_filter=not args.no_shape_filter,
        min_diameter=args.min_diameter,
        max_diameter=args.max_diameter,
        target_diameter_mm=args.target_diameter_mm,
        min_circularity=args.min_circularity,
        min_contrast=args.min_contrast,
        kalman_enabled=not args.no_kalman,
        max_targets=args.max_targets,
        min_confirm_frames=args.min_confirm,
        max_miss_frames=args.max_miss,
        max_jump_px=args.max_jump,
        trace_width=args.trace_width,
        trace_min_step_px=args.trace_min_step,
        show_target_symbol=not args.no_target_symbol,
        show_labels=not args.no_labels,
        log_interval=args.log_interval,
        log_level=str(args.log_level).upper(),
    ).clamped()

    saved = load_saved_settings(args.settings_file)
    if saved:
        cfg = LiveConfig(cfg).update(saved)
        log.info("Loaded saved settings from %s (%d keys)", args.settings_file, len(saved))

    log.info("Starting bittracker v%s (multi-target)", __version__)
    engine = TrackerEngine(cfg, settings_path=args.settings_file)

    try:
        engine.start()
    except Exception as exc:
        log.error("Failed to start camera/tracker: %s", exc)
        return 1

    try:
        server = create_server(cfg.host, cfg.port, engine)
    except Exception as exc:
        log.error("Failed to bind HTTP server on %s:%d: %s", cfg.host, cfg.port, exc)
        engine.stop()
        return 1

    local_ips = _detect_local_ips()
    user = os.getenv("USER", "pi")
    host_name = socket.gethostname()
    log.info("Listening on  : %s:%d", cfg.host, cfg.port)
    for ip in local_ips:
        log.info("Web interface : http://%s:%d", ip, cfg.port)
    log.info("mDNS address  : http://%s.local:%d", host_name, cfg.port)
    log.info("SSH forward   : ssh -L %d:127.0.0.1:%d %s@%s", cfg.port, cfg.port, user, local_ips[0])
    log.info("Press Ctrl+C to stop.")

    shutdown_event = threading.Event()

    def _on_signal(signum, _frame) -> None:
        if not shutdown_event.is_set():
            log.info("Signal %s received — shutting down...", signum)
            shutdown_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    http_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        name="bittracker-http",
        daemon=True,
    )
    http_thread.start()

    try:
        while not shutdown_event.is_set():
            shutdown_event.wait(0.25)
    finally:
        engine.stop()
        server.shutdown()
        server.server_close()
        http_thread.join(timeout=2.0)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
