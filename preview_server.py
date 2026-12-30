"""Preview server for environments without Picamera2/OpenCV.

Runs the real bittracker HTTP server (bittracker/server.py) on 0.0.0.0:3000 so
the web UI, live settings, named config profiles, and local video file
upload/download/delete management work without camera hardware.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any, BinaryIO, Dict, Optional

from bittracker.config import (
    DEFAULT_CONFIGS_DIR,
    DEFAULT_SETTINGS_FILE,
    LiveConfig,
    TrackerConfig,
    delete_config_profile as remove_config_profile,
    list_config_profiles,
    load_active_config_name,
    load_config_profile,
    load_saved_settings,
    save_config_profile as write_config_profile,
    save_settings as write_settings_file,
)
from bittracker.media import (
    VIDEOS_DIR,
    delete_media_file,
    ensure_media_dirs,
    list_media,
    resolve_media_path,
    save_uploaded_file,
)
from bittracker.server import create_server

log = logging.getLogger("bittracker.preview")


class PreviewEngine:
    """Lightweight engine facade providing real config & media file operations without camera/CV."""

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
        active = load_active_config_name(self._settings_path)
        self._active_config_name: Optional[str] = (
            active if (active and active in list_config_profiles(self._configs_dir)) else None
        )
        self._videos_dir = Path(videos_dir)
        ensure_media_dirs(self._videos_dir)

        self._stop_event = threading.Event()
        self._cond = threading.Condition()
        self._status_seq = 0
        self._clear_seq = 0
        self._source_mode = "live"
        self._selected_video: Optional[str] = None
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
        self.webrtc_available = False

    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def stop(self) -> None:
        self._stop_event.set()
        with self._cond:
            self._cond.notify_all()

    def _notify(self) -> None:
        with self._cond:
            self._status_seq += 1
            self._cond.notify_all()

    def notify_stream_state(self) -> None:
        self._notify()

    def add_sse_client(self) -> None:
        pass

    def remove_sse_client(self) -> None:
        pass

    def add_stream_client(self) -> None:
        pass

    def remove_stream_client(self) -> None:
        pass

    def wait_for_jpeg(self, last_seq: int, timeout: float = 0.5):
        self._stop_event.wait(timeout=min(timeout, 0.5))
        return None, 0

    def wait_for_jpeg_http(self, after_seq: int = -1, timeout: float = 0.5):
        self._stop_event.wait(timeout=min(timeout, 0.4))
        return None, 0

    def wait_for_status(self, last_seq: int, last_clear_seq: int, timeout: float = 0.5):
        with self._cond:
            if (
                self._status_seq == last_seq
                and self._clear_seq == last_clear_seq
                and not self._stop_event.is_set()
            ):
                self._cond.wait(timeout=timeout)
            cleared = self._clear_seq != last_clear_seq
            return self.get_status(), self._status_seq, self._clear_seq, [], cleared

    def get_status(self) -> Dict[str, Any]:
        cfg = self.live_config.snapshot()
        return {
            "state": "NO CAMERA" if self._source_mode == "live" else "IDLE",
            "active_count": 0,
            "total_tracks": 0,
            "targets": [],
            "process_ms": 0.0,
            "fps": 0.0,
            "trace_count": 0,
            "frame_width": cfg.width,
            "frame_height": cfg.height,
            "zoom": round(cfg.zoom, 2),
            "mm_per_px": None,
            "precision_mm": None,
            "has_autofocus": False,
            "focus_locked": cfg.af_mode == "manual",
            "lens_position": None,
            "jpeg_seq": 0,
            "video_enabled": bool(cfg.video_enabled),
            "webrtc_available": False,
            "source_mode": self._source_mode,
            "selected_video": self._selected_video,
            "recording": False,
            "rec_file": None,
            "rec_frames": 0,
            "analysis": dict(self._analysis_state),
        }

    def clear_trace(self, reset_tracks: bool = False) -> None:
        with self._cond:
            self._clear_seq += 1
            self._status_seq += 1
            self._cond.notify_all()

    def reset_tracks(self) -> None:
        self._notify()

    def apply_focus(self) -> bool:
        return False

    def trigger_autofocus(self) -> bool:
        return False

    def set_focus_lock(self, locked: bool):
        cfg = self.live_config.snapshot()
        return False, cfg.af_mode == "manual", cfg.to_public_dict()

    def save_settings(self):
        cfg = self.live_config.snapshot()
        try:
            active = self._active_config_name
            if active:
                write_config_profile(active, cfg, configs_dir=self._configs_dir)
            saved_path = write_settings_file(self._settings_path, cfg, active_config=active)
            return True, str(saved_path), cfg.to_public_dict()
        except Exception as exc:
            log.warning("Failed to save settings: %s", exc)
            return False, str(self._settings_path), cfg.to_public_dict()

    def list_configs(self) -> Dict[str, Any]:
        profiles = list_config_profiles(self._configs_dir)
        active = self._active_config_name if self._active_config_name in profiles else None
        self._active_config_name = active
        return {"profiles": profiles, "active": active}

    def save_config_profile(self, name: str) -> Dict[str, Any]:
        cfg = self.live_config.snapshot()
        safe_name = write_config_profile(name, cfg, configs_dir=self._configs_dir)
        self._active_config_name = safe_name
        write_settings_file(self._settings_path, cfg, active_config=safe_name)
        return {
            "ok": True,
            "active": safe_name,
            "profiles": list_config_profiles(self._configs_dir),
            "config": cfg.to_public_dict(),
        }

    def switch_config_profile(self, name: str) -> Dict[str, Any]:
        safe_name, data = load_config_profile(name, configs_dir=self._configs_dir)
        updated = self.live_config.update(data)
        self._active_config_name = safe_name
        write_settings_file(self._settings_path, updated, active_config=safe_name)
        self._notify()
        return {
            "ok": True,
            "active": safe_name,
            "profiles": list_config_profiles(self._configs_dir),
            "config": updated.to_public_dict(),
        }

    def delete_config_profile(self, name: str) -> Dict[str, Any]:
        safe_name, deleted = remove_config_profile(name, configs_dir=self._configs_dir)
        if deleted and self._active_config_name == safe_name:
            self._active_config_name = None
            write_settings_file(self._settings_path, self.live_config.snapshot(), active_config=None)
        return {
            "ok": deleted,
            "deleted": safe_name,
            "active": self._active_config_name,
            "profiles": list_config_profiles(self._configs_dir),
        }

    def list_videos(self) -> Dict[str, Any]:
        data = list_media(self._videos_dir)
        data.update(
            {
                "source_mode": self._source_mode,
                "selected_video": self._selected_video,
                "recording": False,
                "rec_file": None,
                "rec_frames": 0,
                "analysis": dict(self._analysis_state),
            }
        )
        return data

    def upload_video(self, filename: str, stream: BinaryIO, content_length: int) -> Dict[str, Any]:
        return save_uploaded_file(filename, stream, content_length, videos_dir=self._videos_dir)

    def get_video_path(self, name: str, kind: str = "source") -> Path:
        path = resolve_media_path(name, kind=kind, videos_dir=self._videos_dir)
        if not path.is_file():
            raise FileNotFoundError(f"File not found: {name}")
        return path

    def delete_video(self, name: str, kind: str = "source") -> bool:
        deleted = delete_media_file(name, kind=kind, videos_dir=self._videos_dir)
        if deleted and kind == "source" and self._selected_video == name:
            self._selected_video = None
            self._notify()
        return deleted

    def select_source(self, mode: str, filename: Optional[str] = None) -> Dict[str, Any]:
        mode_norm = str(mode or "").strip().lower()
        if mode_norm not in ("live", "file"):
            raise ValueError("Source mode must be 'live' or 'file'")
        if mode_norm == "file":
            if filename:
                self.get_video_path(filename, kind="source")
            self._source_mode = "file"
            if filename is not None:
                self._selected_video = filename or None
        else:
            self._source_mode = "live"
        self._notify()
        return {"source_mode": self._source_mode, "selected_video": self._selected_video}

    def start_recording(self) -> Dict[str, Any]:
        raise ValueError("Camera/OpenCV unavailable in preview environment")

    def stop_recording(self):
        return None

    def start_analysis(self, filename: Optional[str] = None) -> Dict[str, Any]:
        raise ValueError("OpenCV unavailable in preview environment")

    def stop_analysis(self) -> Dict[str, Any]:
        return {"ok": True, "analysis": dict(self._analysis_state)}


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-5s  %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    port = int(os.environ.get("PORT", "3000"))
    cfg = TrackerConfig(host="0.0.0.0", port=port).clamped()
    saved = load_saved_settings(DEFAULT_SETTINGS_FILE)
    if saved:
        cfg = LiveConfig(cfg).update(saved)

    engine = PreviewEngine(cfg)
    server = create_server("0.0.0.0", port, engine)
    log.info("bittracker preview UI listening on http://0.0.0.0:%d (camera/OpenCV disabled in this container)", port)

    shutdown_event = threading.Event()

    def _on_signal(_signum, _frame) -> None:
        shutdown_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    http_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        name="bittracker-preview-http",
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
