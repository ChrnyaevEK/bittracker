"""Background engine coordinating camera capture, multi-target tracking, JPEG streaming, and console logging."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional

from .camera import BaseCamera, open_camera
from .config import LiveConfig, TrackerConfig, compute_crop_rect
from .tracker import FrameResult, MultiTargetTracker

log = logging.getLogger("bittracker")


class TrackerEngine:
    """Runs camera + multi-target CV tracking in a single tight loop with demand-driven JPEG encoding."""

    def __init__(self, config: TrackerConfig) -> None:
        self.live_config = LiveConfig(config)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._camera: Optional[BaseCamera] = None
        self._tracker: Optional[MultiTargetTracker] = None
        self._camera_name: str = "initializing"
        self._frame_width: int = config.width
        self._frame_height: int = config.height

        # Shared JPEG broadcast buffer (zero encoding when stream_clients == 0)
        self._frame_cond = threading.Condition()
        self._latest_jpeg: Optional[bytes] = None
        self._jpeg_seq: int = 0
        self._stream_clients: int = 0
        self._last_encode_ts: float = 0.0

        # Shared telemetry snapshot
        self._status_lock = threading.Lock()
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
        self._camera = open_camera(
            source=cfg.source,
            device=cfg.device,
            width=cfg.width,
            height=cfg.height,
            fps=cfg.fps,
            flip_h=cfg.flip_h,
            flip_v=cfg.flip_v,
            af_mode=cfg.af_mode,
            af_range=cfg.af_range,
            lens_position=cfg.lens_position,
        )
        self._camera_name = self._camera.name
        self._tracker = MultiTargetTracker(max_trace_points=cfg.max_trace_points)
        self._start_ts = time.monotonic()
        self._stop_event.clear()

        self._thread = threading.Thread(target=self._run_loop, name="bittracker-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._frame_cond:
            self._frame_cond.notify_all()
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

    def wait_for_jpeg(self, last_seq: int, timeout: float = 1.0) -> tuple[Optional[bytes], int]:
        with self._frame_cond:
            if self._jpeg_seq == last_seq and not self._stop_event.is_set():
                self._frame_cond.wait(timeout=timeout)
            return self._latest_jpeg, self._jpeg_seq

    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def get_status(self) -> Dict[str, Any]:
        with self._status_lock:
            return dict(self._latest_status)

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
        prev_crop: Optional[tuple[int, int, int, int]] = None
        frames = 0
        consecutive_read_errors = 0

        init_cfg = self.live_config.snapshot()
        log.info(
            "Tracking loop started (polarity=%s, thresh=%s, d=%.0f..%.0fpx, max_targets=%d, zoom=%.2fx)",
            init_cfg.polarity,
            init_cfg.thresh_mode,
            init_cfg.min_diameter,
            init_cfg.max_diameter,
            init_cfg.max_targets,
            init_cfg.zoom,
        )

        while not self._stop_event.is_set():
            gray, color, ts = camera.read()
            if gray is None:
                consecutive_read_errors += 1
                if consecutive_read_errors == 1 or consecutive_read_errors % 30 == 0:
                    log.warning("Camera returned empty frame (%d consecutive)", consecutive_read_errors)
                time.sleep(0.02)
                continue
            consecutive_read_errors = 0

            cfg = self.live_config.snapshot()
            raw_h, raw_w = gray.shape[:2]
            crop = compute_crop_rect(raw_w, raw_h, cfg.zoom, cfg.pan_x, cfg.pan_y)
            if prev_crop is not None and crop != prev_crop:
                tracker.clear_trails(reset_tracks=True)
                log.info(
                    "Crop updated: %dx%d (from %dx%d, zoom=%.2fx) — trails cleared",
                    crop[2] - crop[0],
                    crop[3] - crop[1],
                    raw_w,
                    raw_h,
                    cfg.zoom,
                )
            prev_crop = crop

            if crop != (0, 0, raw_w, raw_h):
                x1, y1, x2, y2 = crop
                gray = gray[y1:y2, x1:x2]
                if color is not None:
                    color = color[y1:y2, x1:x2]

            self._frame_height, self._frame_width = gray.shape[:2]

            result: FrameResult = tracker.process(gray, ts, cfg)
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

            # Demand-driven JPEG encoding (zero CPU overhead when no browser is viewing)
            with self._frame_cond:
                clients = self._stream_clients
            if clients > 0:
                encode_interval = 1.0 / float(max(1, cfg.stream_fps))
                if (ts - self._last_encode_ts) >= encode_interval:
                    canvas = tracker.render_frame(gray, color, result, cfg)
                    ok, encoded = cv2.imencode(
                        ".jpg",
                        canvas,
                        [int(cv2.IMWRITE_JPEG_QUALITY), int(cfg.jpeg_quality)],
                    )
                    if ok:
                        self._last_encode_ts = ts
                        with self._frame_cond:
                            self._latest_jpeg = encoded.tobytes()
                            self._jpeg_seq += 1
                            self._frame_cond.notify_all()

            targets_payload = [
                {
                    "id": tr.track_id,
                    "color": tr.color_hex,
                    "state": tr.state,
                    "x": round(tr.x, 1),
                    "y": round(tr.y, 1),
                    "vx": round(tr.vx, 1),
                    "vy": round(tr.vy, 1),
                    "diameter": round(tr.diameter, 1),
                    "width": tr.width,
                    "height": tr.height,
                    "circularity": round(tr.circularity, 2),
                    "contrast": round(tr.contrast, 1),
                }
                for tr in result.tracks
            ]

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
                "detections_count": result.detections_count,
                "total_tracks": tracker.total_confirmed_tracks,
                "targets": targets_payload,
                "process_ms": round(ms_ema, 2),
                "fps": round(fps_ema, 1),
                "trace_count": result.trace_count,
                "frame_width": self._frame_width,
                "frame_height": self._frame_height,
                "sensor_width": raw_w,
                "sensor_height": raw_h,
                "zoom": round(cfg.zoom, 2),
                "camera": self._camera_name,
                "has_autofocus": bool(camera.has_autofocus),
                "focus_locked": bool(self._focus_locked or cfg.af_mode == "manual"),
                "lens_position": self._live_lens_position,
                "stream_clients": clients,
                "uptime_s": round(ts - self._start_ts, 1),
                "frames": frames,
            }
            with self._status_lock:
                self._latest_status = status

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
