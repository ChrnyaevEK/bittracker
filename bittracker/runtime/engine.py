"""Background engine coordinating camera capture, multi-target tracking, JPEG streaming, and console logging."""

from __future__ import annotations

from collections import deque
from datetime import datetime
import logging
import math
from pathlib import Path
import threading
import time
from typing import Any, BinaryIO, Dict, Optional

from .camera import Picamera2Backend
from .sim_camera import SimCameraBackend
from ..core.config import (
    DEFAULT_CONFIGS_DIR,
    DEFAULT_PROFILE_NAME,
    DEFAULT_SETTINGS_FILE,
    LiveConfig,
    TrackerConfig,
    delete_config_profile as remove_config_profile,
    ensure_default_profile,
    list_config_profiles,
    load_active_config_name,
    load_config_profile,
    save_config_profile as write_config_profile,
    save_settings as write_settings_file,
)
from ..core.media import (
    VIDEOS_DIR,
    VideoRecorder,
    delete_media_file,
    ensure_media_dirs,
    list_media,
    open_video_writer,
    resolve_media_path,
    save_uploaded_file,
)
from ..tracking.scoring import compute_mm_metrics
from ..tracking.tracker import FrameResult, MultiTargetTracker
from ..web.webrtc import WebRTCManager

log = logging.getLogger("bittracker")


class TrackerEngine:
    """Runs camera + multi-target CV tracking in a single tight loop with demand-driven JPEG encoding."""

    def __init__(
        self,
        config: TrackerConfig,
        settings_path: str | Path = DEFAULT_SETTINGS_FILE,
        videos_dir: str | Path = VIDEOS_DIR,
        configs_dir: str | Path = DEFAULT_CONFIGS_DIR,
    ) -> None:
        self.live_config = LiveConfig(config)
        self._settings_path = Path(settings_path)
        self._configs_dir = Path(configs_dir)
        self._configs_dir.mkdir(parents=True, exist_ok=True)
        ensure_default_profile(self.live_config.snapshot(), configs_dir=self._configs_dir)
        active = load_active_config_name(self._settings_path)
        profiles = list_config_profiles(self._configs_dir)
        self._active_config_name: str = (
            active if (active and active in profiles) else DEFAULT_PROFILE_NAME
        )
        self._videos_dir = Path(videos_dir)
        ensure_media_dirs(self._videos_dir)
        self._recorder = VideoRecorder(self._videos_dir)
        self._media_lock = threading.Lock()
        self._engine_step_lock = threading.Lock()
        self._source_mode: str = "live"
        self._selected_video: Optional[str] = None
        self._analysis_stop = threading.Event()
        self._analysis_thread: Optional[threading.Thread] = None
        self._analysis_active: bool = False
        self._analysis_state: Dict[str, Any] = {
            "running": False,
            "filename": None,
            "frame": 0,
            "total": 0,
            "percent": 0.0,
            "result_video": None,
            "error": None,
            "done": False,
        }

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._camera: Optional[Picamera2Backend] = None
        self._sim_camera: Optional[SimCameraBackend] = None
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
            "source_mode": "live",
            "selected_video": None,
            "recording": False,
            "rec_file": None,
            "rec_frames": 0,
            "analysis": dict(self._analysis_state),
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
            lens_position=cfg.lens_position,
            zoom=cfg.zoom,
            pan_x=cfg.pan_x,
            pan_y=cfg.pan_y,
        )
        self._camera_name = self._camera.name
        self._tracker = MultiTargetTracker()
        self._start_ts = time.monotonic()
        self._stop_event.clear()

        self._webrtc.start()
        self._thread = threading.Thread(target=self._run_loop, name="bittracker-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.stop_recording()
        self.stop_analysis()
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
        if self._sim_camera is not None:
            self._sim_camera.close()
            self._sim_camera = None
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
            active = self._active_config_name or DEFAULT_PROFILE_NAME
            self._active_config_name = active
            write_config_profile(active, cfg, configs_dir=self._configs_dir)
            saved_path = write_settings_file(self._settings_path, cfg, active_config=active)
            log.info("Saved settings to %s (config=%s)", saved_path, active)
            return (True, str(saved_path), cfg.to_public_dict())
        except Exception as exc:
            log.warning("Failed to save settings to %s: %s", self._settings_path, exc)
            return (False, str(self._settings_path), cfg.to_public_dict())

    # --- Named config profiles ---

    def list_configs(self) -> Dict[str, Any]:
        ensure_default_profile(self.live_config.snapshot(), configs_dir=self._configs_dir)
        profiles = list_config_profiles(self._configs_dir)
        active = self._active_config_name if self._active_config_name in profiles else DEFAULT_PROFILE_NAME
        self._active_config_name = active
        return {"profiles": profiles, "active": active}

    def save_config_profile(self, name: str) -> Dict[str, Any]:
        cfg = self.live_config.snapshot()
        target = name.strip() if name and name.strip() else (self._active_config_name or DEFAULT_PROFILE_NAME)
        safe_name = write_config_profile(target, cfg, configs_dir=self._configs_dir)
        self._active_config_name = safe_name
        write_settings_file(self._settings_path, cfg, active_config=safe_name)
        log.info("Saved config profile: %s", safe_name)
        return {
            "ok": True,
            "active": safe_name,
            "profiles": list_config_profiles(self._configs_dir),
            "config": cfg.to_public_dict(),
        }

    def switch_config_profile(self, name: str) -> Dict[str, Any]:
        safe_name, data = load_config_profile(name, configs_dir=self._configs_dir)
        prev_cfg = self.live_config.snapshot()
        updated = self.live_config.update(data)
        self._active_config_name = safe_name
        write_settings_file(self._settings_path, updated, active_config=safe_name)
        if any(
            getattr(prev_cfg, k) != getattr(updated, k)
            for k in ("af_mode", "lens_position")
        ):
            self.apply_focus()
        if prev_cfg.video_enabled != updated.video_enabled:
            self.notify_stream_state()
        log.info("Switched to config profile: %s", safe_name)
        return {
            "ok": True,
            "active": safe_name,
            "profiles": list_config_profiles(self._configs_dir),
            "config": updated.to_public_dict(),
        }

    def delete_config_profile(self, name: str) -> Dict[str, Any]:
        safe_name, deleted = remove_config_profile(name, configs_dir=self._configs_dir)
        ensure_default_profile(self.live_config.snapshot(), configs_dir=self._configs_dir)
        switched_cfg = None
        if deleted and self._active_config_name == safe_name:
            res = self.switch_config_profile(DEFAULT_PROFILE_NAME)
            switched_cfg = res.get("config")
        if deleted:
            log.info("Deleted config profile: %s", safe_name)
        payload: Dict[str, Any] = {
            "ok": deleted,
            "deleted": safe_name,
            "active": self._active_config_name,
            "profiles": list_config_profiles(self._configs_dir),
        }
        if switched_cfg is not None:
            payload["config"] = switched_cfg
        return payload

    # --- Local video files, recording, source selection & offline analysis ---

    def _media_status_fields(self) -> Dict[str, Any]:
        rec = self._recorder.status()
        with self._media_lock:
            return {
                "source_mode": self._source_mode,
                "selected_video": self._selected_video,
                "recording": rec["recording"],
                "rec_file": rec["rec_file"],
                "rec_frames": rec["rec_frames"],
                "analysis": dict(self._analysis_state),
            }

    def _push_media_status(self, state_override: Optional[str] = None) -> None:
        fields = self._media_status_fields()
        with self._status_cond:
            self._status_seq += 1
            self._latest_status.update(fields)
            if state_override is not None:
                self._latest_status["state"] = state_override
            self._latest_status["trace_seq"] = self._status_seq
            self._latest_status["clear_seq"] = self._clear_seq
            self._status_cond.notify_all()

    def list_videos(self) -> Dict[str, Any]:
        data = list_media(self._videos_dir)
        data.update(self._media_status_fields())
        return data

    def upload_video(self, filename: str, stream: BinaryIO, content_length: int) -> Dict[str, Any]:
        item = save_uploaded_file(filename, stream, content_length, videos_dir=self._videos_dir)
        log.info("Uploaded video %s (%d bytes)", item["name"], item["size_bytes"])
        return item

    def get_video_path(self, name: str, kind: str = "source") -> Path:
        path = resolve_media_path(name, kind=kind, videos_dir=self._videos_dir)
        if not path.is_file():
            raise FileNotFoundError(f"File not found: {name}")
        return path

    def delete_video(self, name: str, kind: str = "source") -> bool:
        with self._media_lock:
            if kind == "source":
                if self._analysis_active and self._analysis_state.get("filename") == name:
                    raise ValueError("Cannot delete a video while it is being analyzed")
                rec_info = self._recorder.status()
                if rec_info["recording"] and rec_info["rec_file"] == name:
                    raise ValueError("Cannot delete a video while it is being recorded")
        deleted = delete_media_file(name, kind=kind, videos_dir=self._videos_dir)
        if deleted and kind == "source":
            with self._media_lock:
                if self._selected_video == name:
                    self._selected_video = None
            self._push_media_status()
        return deleted

    def _ensure_sim_camera(self, cfg: TrackerConfig) -> SimCameraBackend:
        if self._sim_camera is None:
            self._sim_camera = SimCameraBackend(
                width=cfg.width,
                height=cfg.height,
                fps=cfg.fps,
                zoom=cfg.zoom,
                pan_x=cfg.pan_x,
                pan_y=cfg.pan_y,
            )
        return self._sim_camera

    def select_source(self, mode: str, filename: Optional[str] = None) -> Dict[str, Any]:
        mode_norm = str(mode or "").strip().lower()
        if mode_norm not in ("live", "sim", "file"):
            raise ValueError("Source mode must be 'live', 'sim', or 'file'")

        if mode_norm == "file":
            if filename:
                self.get_video_path(filename, kind="source")
            self.stop_recording()
            with self._media_lock:
                self._source_mode = "file"
                if filename is not None:
                    self._selected_video = filename or None
            self._push_media_status(state_override="IDLE")
        elif mode_norm == "sim":
            self.stop_analysis()
            cfg = self.live_config.snapshot()
            self._ensure_sim_camera(cfg)
            with self._media_lock:
                changed = self._source_mode != "sim"
                self._source_mode = "sim"
            if changed:
                self.clear_trace(reset_tracks=True)
            self._push_media_status(state_override="SEARCHING")
        else:
            self.stop_analysis()
            with self._media_lock:
                changed = self._source_mode != "live"
                self._source_mode = "live"
            if changed:
                self.clear_trace(reset_tracks=True)
            self._push_media_status(state_override="SEARCHING")

        return self._media_status_fields()

    def start_recording(self) -> Dict[str, Any]:
        with self._media_lock:
            if self._source_mode not in ("live", "sim"):
                raise ValueError("Recording is only available in live or simulation mode")
            if self._analysis_active:
                raise ValueError("Cannot record while file analysis is running")
        cfg = self.live_config.snapshot()
        name = self._recorder.start(self._frame_width, self._frame_height, cfg.fps)
        log.info("Started raw video recording: %s", name)
        self._push_media_status()
        return {"ok": True, "name": name, **self._media_status_fields()}

    def stop_recording(self) -> Optional[Dict[str, Any]]:
        info = self._recorder.stop()
        if info is not None:
            log.info(
                "Stopped recording: %s (%d frames, %.2fs, %d bytes)",
                info["name"],
                info["frames"],
                info["duration_s"],
                info["size_bytes"],
            )
            self._push_media_status()
        return info

    def start_analysis(self, filename: Optional[str] = None) -> Dict[str, Any]:
        if self._tracker is None:
            raise ValueError("Tracker is not initialized")
        with self._media_lock:
            if self._analysis_active:
                raise ValueError("Analysis is already running")
            target_name = (filename or self._selected_video or "").strip()
            if not target_name:
                raise ValueError("No video file selected")
        video_path = self.get_video_path(target_name, kind="source")
        self.stop_recording()
        with self._media_lock:
            self._source_mode = "file"
            self._selected_video = video_path.name
            self._analysis_stop.clear()
            self._analysis_active = True
            self._analysis_state = {
                "running": True,
                "filename": video_path.name,
                "frame": 0,
                "total": 0,
                "percent": 0.0,
                "result_video": None,
                "error": None,
                "done": False,
            }
        self._push_media_status(state_override="ANALYZING")
        self._analysis_thread = threading.Thread(
            target=self._run_analysis_loop,
            args=(video_path,),
            name="bittracker-analyze",
            daemon=True,
        )
        self._analysis_thread.start()
        return {"ok": True, **self._media_status_fields()}

    def stop_analysis(self) -> Dict[str, Any]:
        self._analysis_stop.set()
        thread = self._analysis_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._analysis_thread = None
        return {"ok": True, **self._media_status_fields()}

    def _run_analysis_loop(self, video_path: Path) -> None:
        # Ensure live loop has exited any active tracker step before we take ownership.
        with self._engine_step_lock:
            pass

        tracker = self._tracker
        assert tracker is not None

        cap = None
        writer = None
        out_video_path: Optional[Path] = None
        writer_size = (0, 0)
        frame_idx = 0
        total_frames = 0
        fps = 30.0
        ms_ema = 0.0
        error_msg: Optional[str] = None
        last_ui_ts = 0.0
        last_log_ts = time.monotonic()

        try:
            import cv2  # type: ignore

            cap = cv2.VideoCapture(str(video_path))
            if not cap.isOpened():
                raise RuntimeError(f"Could not open video file: {video_path.name}")

            raw_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            if math.isfinite(raw_fps) and 0.5 <= raw_fps <= 240.0:
                fps = raw_fps
            total_frames = max(0, int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0))

            with self._media_lock:
                self._analysis_state["total"] = total_frames

            tracker.clear_trails(reset_tracks=True)
            with self._status_cond:
                self._clear_seq += 1
                self._status_seq += 1
                self._recent_segments.clear()
                self._status_cond.notify_all()

            _, res_dir = ensure_media_dirs(self._videos_dir)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            base_out = res_dir / f"{video_path.stem}_analyzed_{stamp}.mp4"
            log.info("Starting analysis of %s (fps=%.2f, total=%d)", video_path.name, fps, total_frames)

            while not self._analysis_stop.is_set() and not self._stop_event.is_set():
                ok, bgr = cap.read()
                if not ok or bgr is None:
                    break

                gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
                h, w = gray.shape[:2]
                self._frame_height, self._frame_width = h, w

                if writer is None:
                    writer, out_video_path, writer_size = open_video_writer(base_out, w, h, fps)

                cfg = self.live_config.snapshot()
                t = frame_idx / fps
                want_mask = cfg.view_mode == "processed"
                result: FrameResult = tracker.process(gray, t, cfg, capture_mask=want_mask)
                frame_idx += 1
                ms_ema = result.process_ms if ms_ema == 0.0 else (0.85 * ms_ema + 0.15 * result.process_ms)

                base_gray = result.mask if (cfg.view_mode == "processed" and result.mask is not None) else gray
                canvas = tracker.render_frame(base_gray, None if base_gray is result.mask else bgr, result, cfg)

                out_frame = canvas
                if (canvas.shape[1], canvas.shape[0]) != writer_size:
                    out_frame = cv2.resize(canvas, writer_size, interpolation=cv2.INTER_AREA)
                writer.write(out_frame)

                now = time.monotonic()
                pct = round(min(100.0, (frame_idx / total_frames) * 100.0), 1) if total_frames > 0 else 0.0
                with self._media_lock:
                    self._analysis_state["frame"] = frame_idx
                    self._analysis_state["percent"] = pct

                encode_interval = 1.0 / float(max(1, cfg.stream_fps))
                if (now - self._last_encode_ts) >= encode_interval:
                    with self._frame_cond:
                        poll_active = (now - self._last_frame_req_ts) < 2.0
                        http_clients = self._stream_clients + (1 if poll_active else 0)
                        webrtc_clients = self._webrtc_clients
                    if cfg.video_enabled and (http_clients > 0 or webrtc_clients > 0):
                        encoded_bytes = None
                        if http_clients > 0:
                            enc_ok, encoded = cv2.imencode(
                                ".jpg",
                                canvas,
                                [int(cv2.IMWRITE_JPEG_QUALITY), int(cfg.jpeg_quality)],
                            )
                            if enc_ok:
                                encoded_bytes = encoded.tobytes()
                        bgr_copy = canvas.copy() if webrtc_clients > 0 else None
                        if encoded_bytes is not None or bgr_copy is not None:
                            self._last_encode_ts = now
                            with self._frame_cond:
                                if encoded_bytes is not None:
                                    self._latest_jpeg = encoded_bytes
                                    self._jpeg_seq += 1
                                if bgr_copy is not None:
                                    self._latest_bgr = bgr_copy
                                    self._bgr_seq += 1
                                self._frame_cond.notify_all()

                for tid in result.confirmed_ids:
                    tr = next((x for x in result.tracks if x.track_id == tid), None)
                    if tr is not None:
                        log.info(
                            "[ANALYZE t=%.3fs] TRACK #%d LOCKED   pos=(%.1f, %.1f)  d=%.1fpx (%dx%d)  circ=%.2f  pol=%s",
                            t,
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
                    log.info("[ANALYZE t=%.3fs] TRACK #%d ENDED", t, tid)

                if cfg.log_interval > 0 and (now - last_log_ts) >= cfg.log_interval:
                    last_log_ts = now
                    summary = " | ".join(
                        f"#{tr.track_id}({tr.x:.0f},{tr.y:.0f} d={tr.diameter:.1f})"
                        for tr in result.tracks[:6]
                    ) or "none"
                    if len(result.tracks) > 6:
                        summary += f" (+{len(result.tracks) - 6})"
                    log.info(
                        "[ANALYZE] %d/%d (%.1f%%)  t=%.2fs  n=%d  %s  cv=%4.2fms",
                        frame_idx,
                        total_frames,
                        pct,
                        t,
                        len(result.tracks),
                        summary,
                        ms_ema,
                    )

                if (now - last_ui_ts) >= 0.08 or (not cfg.video_enabled and result.new_segments):
                    last_ui_ts = now
                    status = self._build_status(
                        overall_state="ANALYZING",
                        result=result,
                        tracker=tracker,
                        cfg=cfg,
                        fps_ema=1000.0 / max(ms_ema, 0.01),
                        ms_ema=ms_ema,
                    )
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

            if writer is not None:
                writer.release()
                writer = None

            if out_video_path is not None:
                log.info(
                    "Analysis finished: %s (%d frames, %d tracks) -> %s",
                    video_path.name,
                    frame_idx,
                    tracker.total_confirmed_tracks,
                    out_video_path.name,
                )
        except Exception as exc:
            error_msg = str(exc)
            log.warning("Analysis failed for %s: %s", video_path.name, exc)
        finally:
            if cap is not None:
                cap.release()
            if writer is not None:
                writer.release()
            stopped_early = self._analysis_stop.is_set() or self._stop_event.is_set()
            with self._media_lock:
                self._analysis_active = False
                self._analysis_state = {
                    "running": False,
                    "filename": video_path.name,
                    "frame": frame_idx,
                    "total": total_frames or frame_idx,
                    "percent": 100.0 if (not stopped_early and error_msg is None and frame_idx > 0) else (
                        round(min(100.0, (frame_idx / total_frames) * 100.0), 1) if total_frames > 0 else 0.0
                    ),
                    "result_video": out_video_path.name if out_video_path else None,
                    "error": error_msg,
                    "done": out_video_path is not None and error_msg is None,
                }
            self._push_media_status(state_override="ERROR" if error_msg else "IDLE")

    def _build_status(
        self,
        overall_state: str,
        result: FrameResult,
        tracker: MultiTargetTracker,
        cfg: TrackerConfig,
        fps_ema: float,
        ms_ema: float,
    ) -> Dict[str, Any]:
        target_mm = float(cfg.target_diameter_mm)
        mm_per_px, precision_mm, _ = compute_mm_metrics(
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

        has_af = bool(self._camera.has_autofocus) if self._camera is not None else False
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
            "has_autofocus": has_af,
            "focus_locked": bool(self._focus_locked or cfg.af_mode == "manual"),
            "lens_position": self._live_lens_position,
            "jpeg_seq": self._jpeg_seq,
            "video_enabled": bool(cfg.video_enabled),
            "webrtc_available": bool(self._webrtc.available),
        }
        status.update(self._media_status_fields())
        return status

    def clear_trace(self, reset_tracks: bool = False) -> None:
        with self._media_lock:
            if self._analysis_active:
                log.info("Ignoring clear_trace while file analysis is running.")
                return
        if self._tracker is not None:
            self._tracker.clear_trails(reset_tracks=reset_tracks)
            with self._status_cond:
                self._clear_seq += 1
                self._status_seq += 1
                self._recent_segments.clear()
                self._status_cond.notify_all()
            log.info("Persistent trails cleared%s.", " and tracks reset" if reset_tracks else "")

    def reset_tracks(self) -> None:
        with self._media_lock:
            if self._analysis_active:
                log.info("Ignoring reset_tracks while file analysis is running.")
                return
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
        return self._camera.set_focus(cfg.af_mode, cfg.lens_position)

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
        ok = self._camera.set_focus(updated.af_mode, updated.lens_position)
        if ok:
            self._focus_locked = False
            log.info("FOCUS UNLOCKED — autofocus resumed (%s)", updated.af_mode)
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
            return self._camera.set_focus("auto", updated.lens_position)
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

        was_paused = False
        active_source = "live"
        while not self._stop_event.is_set():
            with self._media_lock:
                cur_source = self._source_mode
                paused = cur_source not in ("live", "sim") or self._analysis_active
            if paused:
                was_paused = True
                time.sleep(0.05)
                continue

            cfg = self.live_config.snapshot()
            active_cam: Any = self._ensure_sim_camera(cfg) if cur_source == "sim" else camera
            if was_paused or cur_source != active_source:
                was_paused = False
                active_source = cur_source
                last_frame_ts = time.monotonic()
                prev_fps = -1
                prev_zoom_key = (-1.0, -1.0, -1.0)
                self._camera_name = active_cam.name

            if int(cfg.fps) != prev_fps:
                prev_fps = int(cfg.fps)
                active_cam.set_fps(prev_fps)

            zoom_key = (round(cfg.zoom, 3), round(cfg.pan_x, 3), round(cfg.pan_y, 3))
            if zoom_key != prev_zoom_key:
                prev_zoom_key = zoom_key
                if active_cam.set_crop(cfg.zoom, cfg.pan_x, cfg.pan_y):
                    tracker.clear_trails(reset_tracks=True)

            gray, color, ts = active_cam.read()
            if gray is None:
                consecutive_read_errors += 1
                if consecutive_read_errors == 1 or consecutive_read_errors % 30 == 0:
                    log.warning("Camera returned empty frame (%d consecutive)", consecutive_read_errors)
                time.sleep(0.02)
                continue
            consecutive_read_errors = 0

            self._frame_height, self._frame_width = gray.shape[:2]
            if self._recorder.is_recording:
                self._recorder.write(gray, color)

            with self._frame_cond:
                poll_active = (ts - self._last_frame_req_ts) < 2.0
                http_clients = self._stream_clients + (1 if poll_active else 0)
                webrtc_clients = self._webrtc_clients
                clients = http_clients + webrtc_clients
            encode_interval = 1.0 / float(max(1, cfg.stream_fps))
            encode_due = cfg.video_enabled and clients > 0 and (ts - self._last_encode_ts) >= encode_interval
            want_mask = encode_due and cfg.view_mode == "processed"

            with self._engine_step_lock:
                with self._media_lock:
                    if self._source_mode != cur_source or self._analysis_active:
                        was_paused = True
                        continue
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

            if any(tr.state == "LOCKED" for tr in result.tracks):
                overall_state = "TRACKING"
            elif result.tracks:
                overall_state = "PREDICTING"
            else:
                overall_state = "SEARCHING"

            if active_cam.has_autofocus and (ts - last_meta_ts) >= 0.25:
                last_meta_ts = ts
                val = active_cam.get_lens_position()
                if val is not None:
                    self._live_lens_position = round(val, 2)

            status = self._build_status(
                overall_state=overall_state,
                result=result,
                tracker=tracker,
                cfg=cfg,
                fps_ema=fps_ema,
                ms_ema=ms_ema,
            )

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
