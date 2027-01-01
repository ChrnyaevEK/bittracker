"""Preview server for environments without Picamera2/OpenCV.

Runs the real bittracker HTTP server (bittracker/web/server.py) on 0.0.0.0:3000
with live simulation camera support (10x10 moving circle tracked by the pure-Python
TrackManager), live settings, named config profiles, and local video file management.
"""

from __future__ import annotations

from collections import deque
import logging
import math
import os
from pathlib import Path
import signal
import struct
import sys
import threading
import time
from typing import Any, BinaryIO, Dict, Optional
import zlib

from bittracker.core.config import (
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
    load_saved_settings,
    save_config_profile as write_config_profile,
    save_settings as write_settings_file,
)
from bittracker.core.media import (
    VIDEOS_DIR,
    delete_media_file,
    ensure_media_dirs,
    list_media,
    resolve_media_path,
    save_uploaded_file,
)
from bittracker.runtime.sim_camera import SimCameraBackend
from bittracker.tracking.association import TrackManager
from bittracker.tracking.scoring import Candidate, compute_mm_metrics
from bittracker.web.server import create_server

log = logging.getLogger("bittracker.preview")


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _encode_png_rgb(width: int, height: int, rgb_buf: bytearray) -> bytes:
    stride = width * 3
    raw = bytearray((stride + 1) * height)
    dst = 0
    src = 0
    for _ in range(height):
        raw[dst] = 0
        raw[dst + 1 : dst + 1 + stride] = rgb_buf[src : src + stride]
        dst += stride + 1
        src += stride
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(raw, level=1)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _put_px(buf: bytearray, w: int, h: int, x: int, y: int, r: int, g: int, b: int) -> None:
    if 0 <= x < w and 0 <= y < h:
        idx = (y * w + x) * 3
        buf[idx] = r
        buf[idx + 1] = g
        buf[idx + 2] = b


def _draw_line(
    buf: bytearray,
    w: int,
    h: int,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    color: tuple[int, int, int],
    thickness: int = 1,
) -> None:
    r, g, b = color
    ix0, iy0 = int(round(x0)), int(round(y0))
    ix1, iy1 = int(round(x1)), int(round(y1))
    dx = abs(ix1 - ix0)
    dy = abs(iy1 - iy0)
    sx = 1 if ix0 < ix1 else -1
    sy = 1 if iy0 < iy1 else -1
    err = dx - dy
    rad = max(0, (max(1, int(thickness)) - 1) // 2)
    while True:
        if rad == 0:
            _put_px(buf, w, h, ix0, iy0, r, g, b)
        else:
            for oy in range(-rad, rad + 1):
                for ox in range(-rad, rad + 1):
                    if ox * ox + oy * oy <= rad * rad + 1:
                        _put_px(buf, w, h, ix0 + ox, iy0 + oy, r, g, b)
        if ix0 == ix1 and iy0 == iy1:
            break
        e2 = 2 * err
        if e2 > -dy:
            err -= dy
            ix0 += sx
        if e2 < dx:
            err += dx
            iy0 += sy


def _draw_circle_outline(
    buf: bytearray,
    w: int,
    h: int,
    cx: float,
    cy: float,
    radius: float,
    color: tuple[int, int, int],
) -> None:
    r, g, b = color
    steps = max(24, int(round(2.0 * math.pi * radius * 1.4)))
    for i in range(steps):
        ang = (2.0 * math.pi * i) / steps
        _put_px(buf, w, h, int(round(cx + math.cos(ang) * radius)), int(round(cy + math.sin(ang) * radius)), r, g, b)


def _draw_filled_disc(
    buf: bytearray,
    w: int,
    h: int,
    cx: float,
    cy: float,
    diameter: float,
    fg: tuple[int, int, int],
    bg: tuple[int, int, int],
) -> None:
    rad = max(1.0, diameter * 0.5)
    x0 = max(0, int(math.floor(cx - rad - 1.0)))
    x1 = min(w - 1, int(math.ceil(cx + rad + 1.0)))
    y0 = max(0, int(math.floor(cy - rad - 1.0)))
    y1 = min(h - 1, int(math.ceil(cy + rad + 1.0)))
    fr, fg_c, fb = fg
    br, bg_c, bb = bg
    for py in range(y0, y1 + 1):
        dy = py - cy
        row_off = py * w * 3
        for px in range(x0, x1 + 1):
            dx = px - cx
            dist = math.sqrt(dx * dx + dy * dy)
            alpha = max(0.0, min(1.0, rad + 0.5 - dist))
            if alpha <= 0.0:
                continue
            idx = row_off + px * 3
            if alpha >= 0.999:
                buf[idx] = fr
                buf[idx + 1] = fg_c
                buf[idx + 2] = fb
            else:
                inv = 1.0 - alpha
                buf[idx] = int(br * inv + fr * alpha)
                buf[idx + 1] = int(bg_c * inv + fg_c * alpha)
                buf[idx + 2] = int(bb * inv + fb * alpha)


class _SimCanvas:
    """Minimal pure-Python RGB canvas + persistent trail layer for preview simulation."""

    def __init__(self, width: int, height: int) -> None:
        self.width = width
        self.height = height
        self._trail = bytearray(width * height * 3)
        self._frame = bytearray(width * height * 3)
        self._bg_cache_key: Optional[tuple[int, int, int]] = None
        self._bg_cache = bytearray()

    def ensure_size(self, width: int, height: int) -> None:
        if width == self.width and height == self.height:
            return
        self.width = width
        self.height = height
        self._trail = bytearray(width * height * 3)
        self._frame = bytearray(width * height * 3)
        self._bg_cache_key = None

    def clear_trails(self) -> None:
        self._trail[:] = b"\x00" * len(self._trail)

    def add_segments(self, segments, trace_width: int) -> None:
        for seg in segments:
            b, g, r = seg.color_bgr
            _draw_line(
                self._trail,
                self.width,
                self.height,
                seg.x0,
                seg.y0,
                seg.x1,
                seg.y1,
                (r, g, b),
                thickness=trace_width,
            )

    def render_png(
        self,
        cx: float,
        cy: float,
        diam_px: float,
        tracks,
        cfg: TrackerConfig,
    ) -> bytes:
        w, h = self.width, self.height
        is_processed = cfg.view_mode == "processed"
        bg = (0, 0, 0) if is_processed else (24, 28, 26)
        fg = (255, 255, 255) if is_processed else (245, 245, 245)

        if self._bg_cache_key != bg or len(self._bg_cache) != w * h * 3:
            self._bg_cache = bytearray(bytes(bg) * (w * h))
            self._bg_cache_key = bg

        buf = self._frame
        buf[:] = self._bg_cache

        _draw_filled_disc(buf, w, h, cx, cy, diam_px, fg, bg)

        if cfg.show_overlay and cfg.show_trace:
            trail = self._trail
            n = len(trail)
            for i in range(0, n, 3):
                if trail[i] or trail[i + 1] or trail[i + 2]:
                    buf[i] = trail[i]
                    buf[i + 1] = trail[i + 1]
                    buf[i + 2] = trail[i + 2]

        if cfg.show_overlay:
            for tr in tracks:
                b, g, r = tr.color_bgr if tr.state == "LOCKED" else (60, 195, 255)
                col = (r, g, b)
                if cfg.show_target_symbol:
                    rad = max(5.0, tr.diameter * 0.5)
                    _draw_circle_outline(buf, w, h, tr.x, tr.y, rad + 2.0, col)
                    tick = rad + 9.0
                    gap = rad + 3.0
                    _draw_line(buf, w, h, tr.x - tick, tr.y, tr.x - gap, tr.y, col, 1)
                    _draw_line(buf, w, h, tr.x + gap, tr.y, tr.x + tick, tr.y, col, 1)
                    _draw_line(buf, w, h, tr.x, tr.y - tick, tr.x, tr.y - gap, col, 1)
                    _draw_line(buf, w, h, tr.x, tr.y + gap, tr.x, tr.y + tick, col, 1)
                    _put_px(buf, w, h, int(round(tr.x)), int(round(tr.y)), 255, 255, 255)
                else:
                    _put_px(buf, w, h, int(round(tr.x)), int(round(tr.y)), r, g, b)

        return _encode_png_rgb(w, h, buf)


class PreviewEngine:
    """Preview engine running real config/media APIs plus a live 10x10 circle simulation camera."""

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

        self._stop_event = threading.Event()
        self._frame_cond = threading.Condition()
        self._status_cond = threading.Condition()
        self._lock = threading.Lock()
        self._status_seq = 0
        self._clear_seq = 0
        self._recent_segments: deque[tuple[int, list[list[Any]]]] = deque(maxlen=512)
        self._sse_clients = 0
        self._stream_clients = 0
        self._last_frame_req_ts = -10.0
        self._last_encode_ts = 0.0
        self._latest_frame: Optional[bytes] = None
        self._frame_seq = 0

        # Default to simulation in the hardware-less preview environment.
        self._source_mode = "sim"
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

        self._sim = SimCameraBackend(
            width=config.width,
            height=config.height,
            fps=min(30, config.fps),
            zoom=config.zoom,
            pan_x=config.pan_x,
            pan_y=config.pan_y,
        )
        self._manager = TrackManager()
        self._canvas = _SimCanvas(self._sim.width, self._sim.height)
        self._trace_count = 0
        self._frame_width = self._sim.width
        self._frame_height = self._sim.height
        self._latest_status: Dict[str, Any] = self._build_idle_status(config)

        self._thread = threading.Thread(target=self._run_sim_loop, name="bittracker-preview-sim", daemon=True)
        self._thread.start()

    def _build_idle_status(self, cfg: TrackerConfig) -> Dict[str, Any]:
        return {
            "state": "SEARCHING" if self._source_mode == "sim" else ("NO CAMERA" if self._source_mode == "live" else "IDLE"),
            "active_count": 0,
            "total_tracks": 0,
            "targets": [],
            "process_ms": 0.0,
            "fps": 0.0,
            "trace_count": self._trace_count,
            "frame_width": self._frame_width,
            "frame_height": self._frame_height,
            "zoom": round(cfg.zoom, 2),
            "mm_per_px": None,
            "precision_mm": None,
            "has_autofocus": False,
            "focus_locked": cfg.af_mode == "manual",
            "lens_position": None,
            "jpeg_seq": self._frame_seq,
            "video_enabled": bool(cfg.video_enabled),
            "webrtc_available": False,
            "source_mode": self._source_mode,
            "selected_video": self._selected_video,
            "recording": False,
            "rec_file": None,
            "rec_frames": 0,
            "analysis": dict(self._analysis_state),
        }

    def _run_sim_loop(self) -> None:
        prev_fps = -1
        prev_zoom_key = (-1.0, -1.0, -1.0)
        fps_ema = 0.0
        ms_ema = 0.0
        last_ts = time.monotonic()

        while not self._stop_event.is_set():
            if self._source_mode != "sim":
                self._stop_event.wait(0.05)
                last_ts = time.monotonic()
                continue

            cfg = self.live_config.snapshot()
            sim_fps = max(1, min(30, int(cfg.fps)))
            if sim_fps != prev_fps:
                prev_fps = sim_fps
                self._sim.set_fps(sim_fps)

            zoom_key = (round(cfg.zoom, 3), round(cfg.pan_x, 3), round(cfg.pan_y, 3))
            if zoom_key != prev_zoom_key:
                prev_zoom_key = zoom_key
                self._sim.set_crop(cfg.zoom, cfg.pan_x, cfg.pan_y)
                with self._lock:
                    self._canvas.ensure_size(self._sim.width, self._sim.height)
                    self._canvas.clear_trails()
                    self._manager.reset()
                    self._trace_count = 0
                with self._status_cond:
                    self._clear_seq += 1
                    self._recent_segments.clear()

            t0 = time.perf_counter()
            lx, ly, diam_px, ow, oh, _crop, ts = self._sim.step(pace=True)
            self._frame_width, self._frame_height = ow, oh

            in_bounds = (
                -diam_px <= lx <= ow + diam_px
                and -diam_px <= ly <= oh + diam_px
                and cfg.min_diameter <= diam_px <= cfg.max_diameter
            )
            cands = (
                [
                    Candidate(
                        cx=lx,
                        cy=ly,
                        diameter=diam_px,
                        width=int(round(diam_px)),
                        height=int(round(diam_px)),
                        area=math.pi * (diam_px * 0.5) ** 2,
                        circularity=0.96,
                        aspect_ratio=1.0,
                        extent=0.785,
                        solidity=0.99,
                        contrast=220.0,
                        polarity="bright",
                        score=0.95,
                    )
                ]
                if in_bounds
                else []
            )

            with self._lock:
                self._canvas.ensure_size(ow, oh)
                events = self._manager.update(cands, ts, cfg)
                if events.new_segments:
                    self._canvas.add_segments(events.new_segments, cfg.trace_width)
                    self._trace_count += len(events.new_segments)
                trace_count = self._trace_count
                total_tracks = self._manager.total_confirmed

                with self._frame_cond:
                    poll_active = (ts - self._last_frame_req_ts) < 2.0
                    clients = self._stream_clients + (1 if poll_active else 0)
                encode_interval = 1.0 / float(max(1, min(30, cfg.stream_fps)))
                encode_due = cfg.video_enabled and clients > 0 and (ts - self._last_encode_ts) >= encode_interval
                png_bytes = (
                    self._canvas.render_png(lx, ly, diam_px, events.active_tracks, cfg)
                    if encode_due
                    else None
                )

            proc_ms = (time.perf_counter() - t0) * 1000.0
            ms_ema = proc_ms if ms_ema == 0.0 else (0.85 * ms_ema + 0.15 * proc_ms)
            dt = ts - last_ts
            last_ts = ts
            if dt > 1e-4:
                inst_fps = 1.0 / dt
                fps_ema = inst_fps if fps_ema == 0.0 else (0.85 * fps_ema + 0.15 * inst_fps)

            if png_bytes is not None:
                self._last_encode_ts = ts
                with self._frame_cond:
                    self._latest_frame = png_bytes
                    self._frame_seq += 1
                    self._frame_cond.notify_all()

            target_mm = float(cfg.target_diameter_mm)
            mm_per_px, precision_mm, _ = compute_mm_metrics(
                target_mm,
                (tr.diameter for tr in events.active_tracks),
            )
            targets_payload = []
            for tr in events.active_tracks:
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

            if any(tr.state == "LOCKED" for tr in events.active_tracks):
                overall_state = "TRACKING"
            elif events.active_tracks:
                overall_state = "PREDICTING"
            else:
                overall_state = "SEARCHING"

            status = {
                "state": overall_state,
                "active_count": len(events.active_tracks),
                "total_tracks": total_tracks,
                "targets": targets_payload,
                "process_ms": round(ms_ema, 2),
                "fps": round(fps_ema, 1),
                "trace_count": trace_count,
                "frame_width": ow,
                "frame_height": oh,
                "zoom": round(cfg.zoom, 2),
                "mm_per_px": round(mm_per_px, 4) if mm_per_px is not None else None,
                "precision_mm": round(precision_mm, 4) if precision_mm is not None else None,
                "has_autofocus": False,
                "focus_locked": cfg.af_mode == "manual",
                "lens_position": None,
                "jpeg_seq": self._frame_seq,
                "video_enabled": bool(cfg.video_enabled),
                "webrtc_available": False,
                "source_mode": self._source_mode,
                "selected_video": self._selected_video,
                "recording": False,
                "rec_file": None,
                "rec_frames": 0,
                "analysis": dict(self._analysis_state),
            }

            with self._status_cond:
                self._status_seq += 1
                if not cfg.video_enabled and self._sse_clients > 0 and events.new_segments:
                    encoded_segments: list[list[Any]] = []
                    for seg in events.new_segments:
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

    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def stop(self) -> None:
        self._stop_event.set()
        with self._frame_cond:
            self._frame_cond.notify_all()
        with self._status_cond:
            self._status_cond.notify_all()
        self._thread.join(timeout=2.0)
        self._sim.close()

    def _notify(self) -> None:
        with self._status_cond:
            self._status_seq += 1
            self._latest_status = self._build_idle_status(self.live_config.snapshot())
            self._latest_status["trace_seq"] = self._status_seq
            self._latest_status["clear_seq"] = self._clear_seq
            self._status_cond.notify_all()

    def notify_stream_state(self) -> None:
        with self._frame_cond:
            self._frame_cond.notify_all()
        with self._status_cond:
            self._status_cond.notify_all()

    def add_sse_client(self) -> None:
        with self._status_cond:
            self._sse_clients += 1

    def remove_sse_client(self) -> None:
        with self._status_cond:
            self._sse_clients = max(0, self._sse_clients - 1)

    def add_stream_client(self) -> None:
        with self._frame_cond:
            self._stream_clients += 1

    def remove_stream_client(self) -> None:
        with self._frame_cond:
            self._stream_clients = max(0, self._stream_clients - 1)

    def wait_for_jpeg(self, last_seq: int, timeout: float = 0.5):
        with self._frame_cond:
            if self._frame_seq == last_seq and not self._stop_event.is_set():
                self._frame_cond.wait(timeout=timeout)
            if self._source_mode != "sim":
                return None, self._frame_seq
            return self._latest_frame, self._frame_seq

    def wait_for_jpeg_http(self, after_seq: int = -1, timeout: float = 0.5):
        with self._frame_cond:
            self._last_frame_req_ts = time.monotonic()
            if self._source_mode != "sim":
                return None, self._frame_seq
            if after_seq >= 0 and self._frame_seq == after_seq and not self._stop_event.is_set():
                self._frame_cond.wait(timeout=timeout)
            self._last_frame_req_ts = time.monotonic()
            if self._source_mode != "sim":
                return None, self._frame_seq
            return self._latest_frame, self._frame_seq

    def wait_for_status(self, last_seq: int, last_clear_seq: int, timeout: float = 0.5):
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
            return dict(self._latest_status), self._status_seq, self._clear_seq, segments, cleared

    def get_status(self) -> Dict[str, Any]:
        with self._status_cond:
            return dict(self._latest_status)

    def clear_trace(self, reset_tracks: bool = False) -> None:
        with self._lock:
            self._canvas.clear_trails()
            self._trace_count = 0
            if reset_tracks:
                self._manager.reset()
        with self._status_cond:
            self._clear_seq += 1
            self._status_seq += 1
            self._recent_segments.clear()
            self._status_cond.notify_all()

    def reset_tracks(self) -> None:
        with self._lock:
            self._manager.reset()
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
            active = self._active_config_name or DEFAULT_PROFILE_NAME
            self._active_config_name = active
            write_config_profile(active, cfg, configs_dir=self._configs_dir)
            saved_path = write_settings_file(self._settings_path, cfg, active_config=active)
            return True, str(saved_path), cfg.to_public_dict()
        except Exception as exc:
            log.warning("Failed to save settings: %s", exc)
            return False, str(self._settings_path), cfg.to_public_dict()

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
        self.notify_stream_state()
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
        payload: Dict[str, Any] = {
            "ok": deleted,
            "deleted": safe_name,
            "active": self._active_config_name,
            "profiles": list_config_profiles(self._configs_dir),
        }
        if switched_cfg is not None:
            payload["config"] = switched_cfg
        return payload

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
        if mode_norm not in ("live", "sim", "file"):
            raise ValueError("Source mode must be 'live', 'sim', or 'file'")
        if mode_norm == "file":
            if filename:
                self.get_video_path(filename, kind="source")
            self._source_mode = "file"
            if filename is not None:
                self._selected_video = filename or None
            self._notify()
        elif mode_norm == "sim":
            changed = self._source_mode != "sim"
            self._source_mode = "sim"
            if changed:
                self.clear_trace(reset_tracks=True)
            self._notify()
        else:
            self._source_mode = "live"
            self._notify()
        with self._frame_cond:
            self._frame_cond.notify_all()
        return {"source_mode": self._source_mode, "selected_video": self._selected_video}

    def start_recording(self) -> Dict[str, Any]:
        raise ValueError("Recording unavailable in preview environment (OpenCV not installed)")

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
    log.info("bittracker preview UI listening on http://0.0.0.0:%d (simulation camera active)", port)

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
