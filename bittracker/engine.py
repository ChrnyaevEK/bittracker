"""Background engine coordinating camera capture, multi-target tracking, JPEG streaming, and console logging."""

from __future__ import annotations

from collections import deque
import logging
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional

from .camera import Picamera2Backend
from .config import DEFAULT_SETTINGS_FILE, LiveConfig, TrackerConfig, save_settings as write_settings_file
from .scoring import compute_mm_metrics
from .tracker import FrameResult, MultiTargetTracker
from .webrtc import WebRTCManager

log = logging.getLogger("bittracker")


class TrackerEngine:
    """Runs camera + multi-target CV tracking in a single tight loop with demand-driven JPEG encoding."""

    def __init__(self, config: TrackerConfig, settings_path: str | Path = DEFAULT_SETTINGS_FILE) -> None:
        self.live_config = LiveConfig(config)
        self._settings_path = Path(settings_path)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._camera: Optional[Picamera2Backend] = None
        self._tracker: Optional[MultiTargetTracker] = None
        self._camera_name: str = "initializing"
        self._frame_width: int = config.width
        self._frame_height: int = config.height

        # Shared JPEG broadcast buffer (zero encoding when no viewer is connected)
        self._frame_cond = threading.Condition()
        self._latest_jpeg: Optional[bytes] = None
        self._jpeg_seq: int = 0
        self._latest_bgr: Any = None
        self._bgr_seq: int = 0
        self._stream_clients: int = 0
        self._webrtc_clients: int = 0
        self._last_frame_req_ts: float = -10.0
        self._last_encode_ts: float = 0.0
        self._webrtc = WebRTCManager(self)

        # Shared telemetry snapshot and per-frame notification for trace-only max-rate SSE
        self._status_cond = threading.Condition()
        self._status_seq: int = 0
        self._clear_seq: int = 0
        self._sse_clients: int = 0
        self._recent_segments: deque[tuple[int, list[list[Any]]]] = deque(maxlen=512)
        self._latest_status: Dict[str, Any] = {
            "state": "STARTING",
            "active_count": 0,
            "detections_count": 0,
            "total_tracks": 0,
            "targets": [],
            "process_ms": 0.0,
            "fps": 0.0,
            "trace_count": 0,
            "frame_width": config.width,
            "frame_height": config.height,
            "camera": "initializing",
            "stream_clients": 0,
            "uptime_s": 0.0,
            "frames": 0,
        }

        self._start_ts = time.monotonic()
        self._last_af_mode: str = config.af_mode if config.af_mode in ("continuous", "auto") else "continuous"
        self._focus_locked: bool = False
        self._live_lens_position: Optional[float] = None

    def start(self) -> None:
        cfg = self.live_config.snapshot()
        self._camera = Picamera2Backend(
            width=cfg.width,
            height=cfg.height,
            fps=cfg.fps,
            flip_h=cfg.flip_h,
            flip_v=cfg.flip_v,
            af_mode=cfg.af_mode,
            af_range=cfg.af_range,
            lens_position=cfg.lens_position,
            zoom=cfg.zoom,
            pan_x=cfg.pan_x,
            pan_y=cfg.pan_y,
        )
        self._camera_name = self._camera.name
        self._tracker = MultiTargetTracker(max_trace_points=cfg.max_trace_points)
        self._start_ts = time.monotonic()
        self._stop_event.clear()

        self._webrtc.start()
        self._thread = threading.Thread(target=self._run_loop, name="bittracker-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._frame_cond:
            self._frame_cond.notify_all()
        with self._status_cond:
            self._status_cond.notify_all()
        self._webrtc.stop()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        if self._camera is not None:
            self._camera.close()
            self._camera = None
        log.info("Tracker engine stopped cleanly.")

    def add_stream_client(self) -> None:
        with self._frame_cond:
            self._stream_clients += 1
            count = self._stream_clients
        log.info("Video stream client connected (active: %d)", count)

    def remove_stream_client(self) -> None:
        with self._frame_cond:
            self._stream_clients = max(0, self._stream_clients - 1)
            count = self._stream_clients
        log.info("Video stream client disconnected (active: %d)", count)

    def add_sse_client(self) -> None:
        with self._status_cond:
            self._sse_clients += 1

    def remove_sse_client(self) -> None:
        with self._status_cond:
            self._sse_clients = max(0, self._sse_clients - 1)

    @property
    def webrtc_available(self) -> bool:
        return self._webrtc.available

    def add_webrtc_client(self) -> None:
        with self._frame_cond:
            self._webrtc_clients += 1
            count = self._webrtc_clients
        log.info("WebRTC client connected (active: %d)", count)

    def remove_webrtc_client(self) -> None:
        with self._frame_cond:
            self._webrtc_clients = max(0, self._webrtc_clients - 1)
            count = self._webrtc_clients
        log.info("WebRTC client disconnected (active: %d)", count)

    def get_latest_bgr(self, last_seq: int = -1) -> tuple[Any, int]:
        with self._frame_cond:
            if last_seq >= 0 and self._bgr_seq == last_seq:
                return None, self._bgr_seq
            return self._latest_bgr, self._bgr_seq

    def handle_webrtc_offer(self, sdp: str, sdp_type: str = "offer") -> Optional[dict[str, str]]:
        return self._webrtc.handle_offer(sdp, sdp_type)

    def wait_for_jpeg(self, last_seq: int, timeout: float = 1.0) -> tuple[Optional[bytes], int]:
        with self._frame_cond:
            if self._jpeg_seq == last_seq and not self._stop_event.is_set():
                self._frame_cond.wait(timeout=timeout)
            return self._latest_jpeg, self._jpeg_seq

    def wait_for_jpeg_http(self, after_seq: int = -1, timeout: float = 0.5) -> tuple[Optional[bytes], int]:
        """Single-frame HTTP long-poll helper that marks the viewer active without log spam."""
        with self._frame_cond:
            self._last_frame_req_ts = time.monotonic()
            if after_seq >= 0 and self._jpeg_seq == after_seq and not self._stop_event.is_set():
                self._frame_cond.wait(timeout=timeout)
            self._last_frame_req_ts = time.monotonic()
            return self._latest_jpeg, self._jpeg_seq

    def wait_for_status(
        self,
        last_seq: int,
        last_clear_seq: int,
        timeout: float = 0.5,
    ) -> tuple[Dict[str, Any], int, int, list[list[Any]], bool]:
        """Block until the next tracked frame or clear event, returning missed trail segments."""
        with self._status_cond:
            if (
                self._status_seq == last_seq
                and self._clear_seq == last_clear_seq
                and not self._stop_event.is_set()
            ):
                self._status_cond.wait(timeout=timeout)
            cleared = self._clear_seq != last_clear_seq
            segments: list[list[Any]] = []
            if not cleared:
                for seg_seq, batch in self._recent_segments:
                    if seg_seq > last_seq:
                        segments.extend(batch)
            return (
                dict(self._latest_status),
                self._status_seq,
                self._clear_seq,
                segments,
                cleared,
            )

    def notify_stream_state(self) -> None:
        """Wake waiting MJPEG/SSE threads immediately when video_enabled changes."""
        if not self.live_config.snapshot().video_enabled:
            self._webrtc.close_all()
        with self._frame_cond:
            self._frame_cond.notify_all()
        with self._status_cond:
            self._status_cond.notify_all()

    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def get_status(self) -> Dict[str, Any]:
        with self._status_cond:
            return dict(self._latest_status)

    def save_settings(self) -> tuple[bool, str, dict[str, Any]]:
        cfg = self.live_config.snapshot()
        try:
            saved_path = write_settings_file(self._settings_path, cfg)
            log.info("Saved settings to %s", saved_path)
            return (True, str(saved_path), cfg.to_public_dict())
        except Exception as exc:
            log.warning("Failed to save settings to %s: %s", self._settings_path, exc)
            return (False, str(self._settings_path), cfg.to_public_dict())

    def get_trace(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        if self._tracker is None:
            return []
        pts = self._tracker.get_trace(limit=limit)
        return [
            {
                "id": p.track_id,
                "t": round(p.t - self._start_ts, 4),
                "x": round(p.x, 2),
                "y": round(p.y, 2),
                "d": round(p.diameter, 2),
            }
            for p in pts
        ]

    def clear_trace(self, reset_tracks: bool = False) -> None:
        if self._tracker is not None:
            self._tracker.clear_trails(reset_tracks=reset_tracks)
            with self._status_cond:
                self._clear_seq += 1
                self._status_seq += 1
                self._recent_segments.clear()
                self._status_cond.notify_all()
            log.info("Persistent trails cleared%s.", " and tracks reset" if reset_tracks else "")

    def reset_tracks(self) -> None:
        if self._tracker is not None:
            self._tracker.reset_tracks()
            log.info("Active tracks reset (IDs restarted; drawn trails preserved).")

    def apply_focus(self) -> bool:
        if self._camera is None:
            return False
        cfg = self.live_config.snapshot()
        if cfg.af_mode in ("continuous", "auto"):
            self._last_af_mode = cfg.af_mode
            self._focus_locked = False
        else:
            self._focus_locked = True
            self._live_lens_position = cfg.lens_position
        return self._camera.set_focus(cfg.af_mode, cfg.af_range, cfg.lens_position)

    def set_focus_lock(self, locked: bool) -> tuple[bool, bool, dict[str, Any]]:
        cfg = self.live_config.snapshot()
        if self._camera is None:
            return (False, self._focus_locked, cfg.to_public_dict())

        if locked:
            ok, pos = self._camera.lock_focus(cfg.lens_position)
            if ok:
                self._focus_locked = True
                self._live_lens_position = pos
                updated = self.live_config.update({"af_mode": "manual", "lens_position": pos})
                return (True, True, updated.to_public_dict())
            return (False, self._focus_locked, cfg.to_public_dict())

        target_mode = self._last_af_mode if self._last_af_mode in ("continuous", "auto") else "continuous"
        updated = self.live_config.update({"af_mode": target_mode})
        ok = self._camera.set_focus(updated.af_mode, updated.af_range, updated.lens_position)
        if ok:
            self._focus_locked = False
            log.info("FOCUS UNLOCKED — autofocus resumed (%s/%s)", updated.af_mode, updated.af_range)
        return (ok, self._focus_locked, updated.to_public_dict())

    def trigger_autofocus(self) -> bool:
        if self._camera is None:
            return False
        cfg = self.live_config.snapshot()
        # If currently locked in manual mode, switch to single-shot AF to scan without staying unlocked forever?
        # Switch cleanly to auto so the user can inspect and hit Lock Focus again.
        if cfg.af_mode == "manual":
            self._focus_locked = False
            updated = self.live_config.update({"af_mode": "auto"})
            return self._camera.set_focus("auto", updated.af_range, updated.lens_position)
        return self._camera.trigger_autofocus()

    def _run_loop(self) -> None:
        import cv2  # type: ignore

        camera = self._camera
        tracker = self._tracker
        assert camera is not None and tracker is not None

        fps_ema = 0.0
        ms_ema = 0.0
        last_frame_ts = time.monotonic()
        last_log_ts = time.monotonic()
        last_meta_ts = 0.0
        init_cfg = self.live_config.snapshot()
        prev_fps: int = int(init_cfg.fps)
        prev_zoom_key: tuple[float, float, float] = (
            round(init_cfg.zoom, 3),
            round(init_cfg.pan_x, 3),
            round(init_cfg.pan_y, 3),
        )
        frames = 0
        consecutive_read_errors = 0

        log.info(
            "Tracking loop started (fps=%d, polarity=%s, thresh=%s, d=%.0f..%.0fpx, max_targets=%d, zoom=%.2fx)",
            init_cfg.fps,
            init_cfg.polarity,
            init_cfg.thresh_mode,
            init_cfg.min_diameter,
            init_cfg.max_diameter,
            init_cfg.max_targets,
            init_cfg.zoom,
        )

        while not self._stop_event.is_set():
            cfg = self.live_config.snapshot()
            if int(cfg.fps) != prev_fps:
                prev_fps = int(cfg.fps)
                camera.set_fps(prev_fps)

            zoom_key = (round(cfg.zoom, 3), round(cfg.pan_x, 3), round(cfg.pan_y, 3))
            if zoom_key != prev_zoom_key:
                prev_zoom_key = zoom_key
                if camera.set_crop(cfg.zoom, cfg.pan_x, cfg.pan_y):
                    tracker.clear_trails(reset_tracks=True)

            gray, color, ts = camera.read()
            if gray is None:
                consecutive_read_errors += 1
                if consecutive_read_errors == 1 or consecutive_read_errors % 30 == 0:
                    log.warning("Camera returned empty frame (%d consecutive)", consecutive_read_errors)
                time.sleep(0.02)
                continue
            consecutive_read_errors = 0

            self._frame_height, self._frame_width = gray.shape[:2]

            with self._frame_cond:
                poll_active = (ts - self._last_frame_req_ts) < 2.0
                http_clients = self._stream_clients + (1 if poll_active else 0)
                webrtc_clients = self._webrtc_clients
                clients = http_clients + webrtc_clients
            encode_interval = 1.0 / float(max(1, cfg.stream_fps))
            encode_due = cfg.video_enabled and clients > 0 and (ts - self._last_encode_ts) >= encode_interval
            want_mask = encode_due and cfg.view_mode == "processed"

            result: FrameResult = tracker.process(gray, ts, cfg, capture_mask=want_mask)
            frames += 1

            dt = ts - last_frame_ts
            last_frame_ts = ts
            if dt > 1e-4:
                inst_fps = 1.0 / dt
                fps_ema = inst_fps if fps_ema == 0.0 else (0.85 * fps_ema + 0.15 * inst_fps)
            ms_ema = result.process_ms if ms_ema == 0.0 else (0.85 * ms_ema + 0.15 * result.process_ms)

            # Log birth and expiry events cleanly
            for tid in result.confirmed_ids:
                tr = next((x for x in result.tracks if x.track_id == tid), None)
                if tr is not None:
                    log.info(
                        "TRACK #%d LOCKED   pos=(%.1f, %.1f)  d=%.1fpx (%dx%d)  circ=%.2f  pol=%s",
                        tr.track_id,
                        tr.x,
                        tr.y,
                        tr.diameter,
                        tr.width,
                        tr.height,
                        tr.circularity,
                        tr.polarity,
                    )
            for tid in result.expired_ids:
                log.info("TRACK #%d ENDED    (trail kept on stream until reload/clear)", tid)

            # Demand-driven rendering/encoding (skip JPEG completely when only WebRTC is connected)
            if encode_due:
                base_gray = result.mask if (cfg.view_mode == "processed" and result.mask is not None) else gray
                canvas = tracker.render_frame(base_gray, None if base_gray is result.mask else color, result, cfg)
                encoded_bytes = None
                if http_clients > 0:
                    ok, encoded = cv2.imencode(
                        ".jpg",
                        canvas,
                        [int(cv2.IMWRITE_JPEG_QUALITY), int(cfg.jpeg_quality)],
                    )
                    if ok:
                        encoded_bytes = encoded.tobytes()
                bgr_copy = canvas.copy() if webrtc_clients > 0 else None
                if encoded_bytes is not None or bgr_copy is not None:
                    self._last_encode_ts = ts
                    with self._frame_cond:
                        if encoded_bytes is not None:
                            self._latest_jpeg = encoded_bytes
                            self._jpeg_seq += 1
                        if bgr_copy is not None:
                            self._latest_bgr = bgr_copy
                            self._bgr_seq += 1
                        self._frame_cond.notify_all()

            target_mm = float(cfg.target_diameter_mm)
            mm_per_px, precision_mm, measured_d_px = compute_mm_metrics(
                target_mm,
                (tr.diameter for tr in result.tracks),
            )

            targets_payload = []
            for tr in result.tracks:
                item: Dict[str, Any] = {
                    "id": tr.track_id,
                    "color": tr.color_hex,
                    "state": tr.state,
                    "x": round(tr.x, 2),
                    "y": round(tr.y, 2),
                    "diameter": round(tr.diameter, 1),
                }
                if target_mm > 0.0 and tr.diameter > 0.0:
                    t_scale = target_mm / tr.diameter
                    item["mm_per_px"] = round(t_scale, 4)
                    item["x_mm"] = round(tr.x * t_scale, 3)
                    item["y_mm"] = round(tr.y * t_scale, 3)
                targets_payload.append(item)

            if any(tr.state == "LOCKED" for tr in result.tracks):
                overall_state = "TRACKING"
            elif result.tracks:
                overall_state = "PREDICTING"
            else:
                overall_state = "SEARCHING"

            if camera.has_autofocus and (ts - last_meta_ts) >= 0.25:
                last_meta_ts = ts
                val = camera.get_lens_position()
                if val is not None:
                    self._live_lens_position = round(val, 2)

            status = {
                "state": overall_state,
                "active_count": len(result.tracks),
                "total_tracks": tracker.total_confirmed_tracks,
                "targets": targets_payload,
                "process_ms": round(ms_ema, 2),
                "fps": round(fps_ema, 1),
                "trace_count": result.trace_count,
                "frame_width": self._frame_width,
                "frame_height": self._frame_height,
                "zoom": round(cfg.zoom, 2),
                "mm_per_px": round(mm_per_px, 4) if mm_per_px is not None else None,
                "precision_mm": round(precision_mm, 4) if precision_mm is not None else None,
                "has_autofocus": bool(camera.has_autofocus),
                "focus_locked": bool(self._focus_locked or cfg.af_mode == "manual"),
                "lens_position": self._live_lens_position,
                "jpeg_seq": self._jpeg_seq,
                "video_enabled": bool(cfg.video_enabled),
                "webrtc_available": bool(self._webrtc.available),
            }

            with self._status_cond:
                self._status_seq += 1
                if not cfg.video_enabled and self._sse_clients > 0 and result.new_segments:
                    encoded_segments: list[list[Any]] = []
                    for seg in result.new_segments:
                        b, g, r = seg.color_bgr
                        encoded_segments.append(
                            [
                                seg.track_id,
                                f"#{r:02x}{g:02x}{b:02x}",
                                round(seg.x0, 2),
                                round(seg.y0, 2),
                                round(seg.x1, 2),
                                round(seg.y1, 2),
                            ]
                        )
                    self._recent_segments.append((self._status_seq, encoded_segments))
                status["trace_seq"] = self._status_seq
                status["clear_seq"] = self._clear_seq
                self._latest_status = status
                self._status_cond.notify_all()

            if cfg.log_interval > 0 and (ts - last_log_ts) >= cfg.log_interval:
                last_log_ts = ts
                if result.tracks:
                    summary = " | ".join(
                        f"#{t.track_id}({t.x:.0f},{t.y:.0f} d={t.diameter:.1f})"
                        for t in result.tracks[:6]
                    )
                    if len(result.tracks) > 6:
                        summary += f" (+{len(result.tracks) - 6})"
                    log.info(
                        "[%s] n=%d  %s  fps=%4.1f  cv=%4.2fms  pts=%d  viewers=%d",
                        overall_state,
                        len(result.tracks),
                        summary,
                        fps_ema,
                        ms_ema,
                        result.trace_count,
                        clients,
                    )
                else:
                    log.info(
                        "[SEARCHING] n=0  fps=%4.1f  cv=%4.2fms  pts=%d  viewers=%d",
                        fps_ema,
                        ms_ema,
                        result.trace_count,
                        clients,
                    )
