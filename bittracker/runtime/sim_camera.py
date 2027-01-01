"""Simulated camera backend producing a 10x10 circular target with random motion."""

from __future__ import annotations

import logging
import math
import random
import threading
import time
from typing import Optional, Tuple

from ..core.config import compute_output_size, compute_scaler_crop

log = logging.getLogger("bittracker.sim_camera")

DEFAULT_TARGET_DIAMETER = 10.0


class SimulatedTarget:
    """Pure-Python 2D random-motion simulator for a circular target."""

    def __init__(
        self,
        width: int,
        height: int,
        diameter: float = DEFAULT_TARGET_DIAMETER,
        seed: Optional[int] = None,
    ) -> None:
        self.width = max(32, int(width))
        self.height = max(32, int(height))
        self.diameter = float(diameter)
        self.radius = self.diameter * 0.5
        self._rng = random.Random(seed)

        self.x = self.width * 0.5
        self.y = self.height * 0.5
        angle = self._rng.uniform(0.0, 2.0 * math.pi)
        speed = self._rng.uniform(60.0, 120.0)
        self.vx = math.cos(angle) * speed
        self.vy = math.sin(angle) * speed
        self._next_impulse_in = self._rng.uniform(0.6, 2.2)

    def reset(self) -> None:
        self.x = self.width * 0.5
        self.y = self.height * 0.5
        angle = self._rng.uniform(0.0, 2.0 * math.pi)
        speed = self._rng.uniform(60.0, 120.0)
        self.vx = math.cos(angle) * speed
        self.vy = math.sin(angle) * speed
        self._next_impulse_in = self._rng.uniform(0.6, 2.2)

    def step(self, dt: float) -> Tuple[float, float]:
        dt_c = max(0.0, min(0.25, float(dt)))
        if dt_c <= 0.0:
            return (self.x, self.y)

        # Occasional random heading/speed impulse for organic multi-directional motion.
        self._next_impulse_in -= dt_c
        if self._next_impulse_in <= 0.0:
            angle = self._rng.uniform(0.0, 2.0 * math.pi)
            speed = self._rng.uniform(50.0, 150.0)
            self.vx = 0.35 * self.vx + 0.65 * (math.cos(angle) * speed)
            self.vy = 0.35 * self.vy + 0.65 * (math.sin(angle) * speed)
            self._next_impulse_in = self._rng.uniform(0.5, 2.0)

        # Continuous random wandering acceleration.
        accel_sigma = 180.0
        self.vx += self._rng.gauss(0.0, accel_sigma) * math.sqrt(dt_c)
        self.vy += self._rng.gauss(0.0, accel_sigma) * math.sqrt(dt_c)

        # Keep speed in a lively, trackable range.
        speed = math.hypot(self.vx, self.vy)
        min_speed, max_speed = 25.0, 165.0
        if speed < min_speed:
            angle = self._rng.uniform(0.0, 2.0 * math.pi) if speed < 1e-3 else math.atan2(self.vy, self.vx)
            self.vx = math.cos(angle) * min_speed
            self.vy = math.sin(angle) * min_speed
        elif speed > max_speed:
            scale = max_speed / speed
            self.vx *= scale
            self.vy *= scale

        self.x += self.vx * dt_c
        self.y += self.vy * dt_c

        pad = min(self.radius + 8.0, self.width * 0.25, self.height * 0.25)
        min_x = pad
        max_x = max(min_x, self.width - 1.0 - pad)
        min_y = pad
        max_y = max(min_y, self.height - 1.0 - pad)

        if self.x < min_x:
            self.x = min_x + (min_x - self.x)
            self.vx = abs(self.vx)
        elif self.x > max_x:
            self.x = max_x - (self.x - max_x)
            self.vx = -abs(self.vx)

        if self.y < min_y:
            self.y = min_y + (min_y - self.y)
            self.vy = abs(self.vy)
        elif self.y > max_y:
            self.y = max_y - (self.y - max_y)
            self.vy = -abs(self.vy)

        self.x = max(min_x, min(max_x, self.x))
        self.y = max(min_y, min(max_y, self.y))
        return (self.x, self.y)


class SimCameraBackend:
    """Synthetic camera matching Picamera2Backend with a 10x10 bright circle target."""

    name = "simulation"
    has_autofocus: bool = False
    has_scaler_crop: bool = True

    def __init__(
        self,
        width: int = 640,
        height: int = 480,
        fps: int = 30,
        zoom: float = 1.0,
        pan_x: float = 0.5,
        pan_y: float = 0.5,
        target_diameter: float = DEFAULT_TARGET_DIAMETER,
        seed: Optional[int] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._base_width = max(64, int(width))
        self._base_height = max(48, int(height))
        self._fps = max(1, min(120, int(fps)))
        self._zoom = max(1.0, min(8.0, float(zoom)))
        self._pan_x = max(0.0, min(1.0, float(pan_x)))
        self._pan_y = max(0.0, min(1.0, float(pan_y)))
        self._width, self._height = compute_output_size(self._base_width, self._base_height, self._zoom)
        self._crop = compute_scaler_crop(
            (0, 0, self._base_width, self._base_height),
            self._zoom,
            self._pan_x,
            self._pan_y,
        )
        self.target = SimulatedTarget(
            self._base_width,
            self._base_height,
            diameter=target_diameter,
            seed=seed,
        )
        self._last_step_ts: Optional[float] = None
        self._next_frame_ts: float = time.monotonic()
        self._noise_rng = random.Random(seed)
        self._np = None
        try:
            import numpy as np  # type: ignore

            self._np = np
        except ImportError:
            self._np = None

        log.info(
            "Opened simulation camera: %dx%d (base %dx%d) target=%dfps circle=%.0fx%.0fpx",
            self._width,
            self._height,
            self._base_width,
            self._base_height,
            self._fps,
            self.target.diameter,
            self.target.diameter,
        )

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height

    @property
    def crop(self) -> Tuple[int, int, int, int]:
        return self._crop

    def set_fps(self, fps: int) -> bool:
        with self._lock:
            self._fps = max(1, min(120, int(fps)))
        return True

    def set_crop(self, zoom: float, pan_x: float = 0.5, pan_y: float = 0.5) -> bool:
        with self._lock:
            self._zoom = max(1.0, min(8.0, float(zoom)))
            self._pan_x = max(0.0, min(1.0, float(pan_x)))
            self._pan_y = max(0.0, min(1.0, float(pan_y)))
            self._width, self._height = compute_output_size(self._base_width, self._base_height, self._zoom)
            self._crop = compute_scaler_crop(
                (0, 0, self._base_width, self._base_height),
                self._zoom,
                self._pan_x,
                self._pan_y,
            )
        return True

    def set_focus(self, af_mode: str, lens_position: float = 0.0) -> bool:
        return False

    def get_lens_position(self) -> Optional[float]:
        return None

    def lock_focus(self, fallback_pos: float = 0.0) -> Tuple[bool, float]:
        return (False, float(fallback_pos))

    def trigger_autofocus(self) -> bool:
        return False

    def step(
        self,
        now: Optional[float] = None,
        pace: bool = True,
    ) -> Tuple[float, float, float, int, int, Tuple[int, int, int, int], float]:
        """Advance simulation and return (local_x, local_y, diam_px, out_w, out_h, crop, ts)."""
        if pace:
            interval = 1.0 / float(self._fps)
            cur = time.monotonic()
            if cur < self._next_frame_ts:
                time.sleep(min(interval, self._next_frame_ts - cur))
            ts = time.monotonic()
            self._next_frame_ts = max(self._next_frame_ts + interval, ts)
        else:
            ts = time.monotonic() if now is None else float(now)

        with self._lock:
            dt = (1.0 / float(self._fps)) if self._last_step_ts is None else max(0.0, min(0.25, ts - self._last_step_ts))
            self._last_step_ts = ts
            wx, wy = self.target.step(dt)
            cx, cy, cw, ch = self._crop
            ow, oh = self._width, self._height
            sx = ow / float(max(1, cw))
            sy = oh / float(max(1, ch))
            lx = (wx - cx) * sx
            ly = (wy - cy) * sy
            diam_px = self.target.diameter * 0.5 * (sx + sy)
            return (lx, ly, diam_px, ow, oh, (cx, cy, cw, ch), ts)

    def read(self) -> Tuple[Optional[object], Optional[object], float]:
        """Generate a grayscale uint8 numpy frame containing the 10x10 bright circle."""
        if self._np is None:
            return None, None, time.monotonic()

        lx, ly, diam_px, ow, oh, _crop, ts = self.step(pace=True)
        np = self._np

        frame = np.full((oh, ow), 24, dtype=np.uint8)
        # Draw faint dark-grid reference noise so adaptive thresholding behaves naturally.
        noise = np.random.randint(-3, 4, size=(oh, ow), dtype=np.int16)
        frame = np.clip(frame.astype(np.int16) + noise, 0, 255).astype(np.uint8)

        rad = max(1.0, diam_px * 0.5)
        x0 = max(0, int(math.floor(lx - rad - 1.0)))
        x1 = min(ow, int(math.ceil(lx + rad + 2.0)))
        y0 = max(0, int(math.floor(ly - rad - 1.0)))
        y1 = min(oh, int(math.ceil(ly + rad + 2.0)))
        if x1 > x0 and y1 > y0:
            yy, xx = np.ogrid[y0:y1, x0:x1]
            dist = np.sqrt((xx - lx) ** 2 + (yy - ly) ** 2)
            # Crisp 10x10 bright circular spot with light 1px anti-aliased rim.
            alpha = np.clip(rad + 0.5 - dist, 0.0, 1.0)
            patch = frame[y0:y1, x0:x1].astype(np.float32)
            frame[y0:y1, x0:x1] = np.clip(patch * (1.0 - alpha) + 245.0 * alpha, 0, 255).astype(np.uint8)

        return np.ascontiguousarray(frame), None, ts

    def close(self) -> None:
        log.info("Simulation camera closed.")
