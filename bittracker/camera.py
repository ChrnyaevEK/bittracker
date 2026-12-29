"""Camera backends for Raspberry Pi (Picamera2 CSI), USB V4L2, video files, and synthetic test."""

from __future__ import annotations

import logging
import math
import time
from typing import Optional, Tuple

log = logging.getLogger("bittracker.camera")


class BaseCamera:
    """Common interface returning (gray_frame, color_frame_or_none, timestamp)."""

    name: str = "base"
    has_autofocus: bool = False

    def read(self) -> Tuple[Optional[object], Optional[object], float]:
        raise NotImplementedError

    def set_focus(self, af_mode: str, af_range: str, lens_position: float = 0.0) -> bool:
        return False

    def trigger_autofocus(self) -> bool:
        return False

    def get_lens_position(self) -> Optional[float]:
        return None

    def lock_focus(self, fallback_pos: float = 0.0) -> Tuple[bool, float]:
        return (False, float(fallback_pos))

    def close(self) -> None:
        pass


class Picamera2Backend(BaseCamera):
    """Native Raspberry Pi CSI camera using Picamera2 with zero-copy YUV420 luminance."""

    name = "picamera2"

    def __init__(
        self,
        width: int,
        height: int,
        fps: int,
        flip_h: bool,
        flip_v: bool,
        af_mode: str = "continuous",
        af_range: str = "full",
        lens_position: float = 0.0,
    ) -> None:
        from picamera2 import Picamera2  # type: ignore
        import libcamera  # type: ignore
        import numpy as np  # type: ignore

        self._np = np
        self._libcamera = libcamera
        self._picam2 = Picamera2()
        self._width = int(width)
        self._height = int(height)
        self._flip_h = flip_h
        self._flip_v = flip_v
        self._last_lens_position: Optional[float] = None

        transform = libcamera.Transform(
            hflip=1 if flip_h else 0,
            vflip=1 if flip_v else 0,
        )
        config = self._picam2.create_video_configuration(
            main={"size": (self._width, self._height), "format": "YUV420"},
            controls={"FrameRate": float(fps)},
            buffer_count=4,
            transform=transform,
        )
        self._picam2.configure(config)
        self._picam2.start()

        # Enable motorized autofocus when supported (e.g. Raspberry Pi Camera Module 3 / IMX708).
        cam_controls = getattr(self._picam2, "camera_controls", {}) or {}
        self.has_autofocus = "AfMode" in cam_controls
        if self.has_autofocus:
            self.set_focus(af_mode, af_range, lens_position)
        else:
            log.info("Camera does not advertise AfMode control (fixed-focus lens).")

        # Allow auto-exposure / initial autofocus a brief moment to settle
        time.sleep(0.25)
        log.info(
            "Opened Picamera2 CSI camera: %dx%d @ %dfps (YUV420 Y-plane, autofocus=%s)",
            self._width,
            self._height,
            fps,
            f"{af_mode}/{af_range}" if self.has_autofocus else "n/a",
        )

    def set_focus(self, af_mode: str, af_range: str, lens_position: float = 0.0) -> bool:
        if not self.has_autofocus:
            return False
        controls = self._libcamera.controls
        mode_map = {
            "continuous": controls.AfModeEnum.Continuous,
            "auto": controls.AfModeEnum.Auto,
            "manual": controls.AfModeEnum.Manual,
        }
        range_map = {
            "full": controls.AfRangeEnum.Full,
            "macro": controls.AfRangeEnum.Macro,
            "normal": controls.AfRangeEnum.Normal,
        }
        mode = (af_mode or "continuous").lower()
        rng = (af_range or "full").lower()

        ctrl: dict[str, object] = {
            "AfMode": mode_map.get(mode, controls.AfModeEnum.Continuous),
        }
        if mode == "manual":
            ctrl["LensPosition"] = max(0.0, min(15.0, float(lens_position)))
        else:
            ctrl["AfRange"] = range_map.get(rng, controls.AfRangeEnum.Full)
            if hasattr(controls, "AfSpeedEnum"):
                ctrl["AfSpeed"] = controls.AfSpeedEnum.Fast
            if mode == "auto" and hasattr(controls, "AfTriggerEnum"):
                ctrl["AfTrigger"] = controls.AfTriggerEnum.Start

        try:
            self._picam2.set_controls(ctrl)
            if mode == "manual":
                self._last_lens_position = float(ctrl["LensPosition"])
                dist = "∞" if self._last_lens_position < 0.05 else f"~{100.0 / self._last_lens_position:.0f}cm"
                log.info("Focus set: mode=manual, lens=%.2f D (%s)", self._last_lens_position, dist)
            else:
                log.info("Autofocus set: mode=%s, range=%s, speed=fast", mode, rng)
            return True
        except Exception as exc:
            log.warning("Failed to apply focus controls (%s): %s", ctrl, exc)
            return False

    def get_lens_position(self) -> Optional[float]:
        if not self.has_autofocus:
            return None
        try:
            meta = self._picam2.capture_metadata()
            val = meta.get("LensPosition") if isinstance(meta, dict) else None
            if val is not None:
                self._last_lens_position = max(0.0, min(15.0, float(val)))
        except Exception as exc:
            log.debug("Unable to read LensPosition metadata: %s", exc)
        return self._last_lens_position

    def lock_focus(self, fallback_pos: float = 0.0) -> Tuple[bool, float]:
        if not self.has_autofocus:
            return (False, float(fallback_pos))
        current = self.get_lens_position()
        pos = fallback_pos if current is None else current
        pos = round(max(0.0, min(15.0, float(pos))), 2)
        ok = self.set_focus("manual", "full", pos)
        if ok:
            dist = "∞" if pos < 0.05 else f"~{100.0 / pos:.0f}cm"
            log.info("FOCUS LOCKED at %.2f D (%s)", pos, dist)
        return (ok, pos)

    def trigger_autofocus(self) -> bool:
        if not self.has_autofocus:
            return False
        controls = self._libcamera.controls
        try:
            if hasattr(controls, "AfTriggerEnum"):
                self._picam2.set_controls({"AfTrigger": controls.AfTriggerEnum.Start})
                log.info("Triggered autofocus cycle.")
                return True
        except Exception as exc:
            log.warning("Failed to trigger autofocus: %s", exc)
        return False

    def read(self) -> Tuple[Optional[object], Optional[object], float]:
        yuv = self._picam2.capture_array("main")
        ts = time.monotonic()
        if yuv is None:
            return None, None, ts
        # YUV420 first `height` rows are the grayscale Y plane; slice width to ignore row padding.
        gray = self._np.ascontiguousarray(yuv[: self._height, : self._width])
        return gray, None, ts

    def close(self) -> None:
        try:
            self._picam2.stop()
            self._picam2.close()
        except Exception as exc:
            log.debug("Error closing Picamera2: %s", exc)


class OpenCVCameraBackend(BaseCamera):
    """V4L2 USB camera or video file backend via OpenCV VideoCapture."""

    def __init__(
        self,
        device: str,
        width: int,
        height: int,
        fps: int,
        flip_h: bool,
        flip_v: bool,
        is_file: bool = False,
    ) -> None:
        import cv2  # type: ignore

        self._cv2 = cv2
        self._is_file = is_file
        self._flip_h = flip_h
        self._flip_v = flip_v
        self._target_fps = max(1, int(fps))
        self._frame_interval = 1.0 / float(self._target_fps)
        self._last_read_ts = 0.0

        source: int | str
        if is_file:
            source = device
            self.name = f"video({device})"
            self._cap = cv2.VideoCapture(source)
        else:
            if device.isdigit():
                source = int(device)
                self.name = f"v4l2(/dev/video{source})"
            else:
                source = device
                self.name = f"v4l2({source})"
            self._cap = cv2.VideoCapture(source, cv2.CAP_V4L2)
            if not self._cap.isOpened():
                self._cap = cv2.VideoCapture(source)

            # Request MJPG first so USB webcams sustain 30-60 FPS over USB 2.0 on Pi
            self._cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, int(width))
            self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(height))
            self._cap.set(cv2.CAP_PROP_FPS, float(fps))
            self._cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

        if not self._cap.isOpened():
            raise RuntimeError(f"Failed to open camera source: {source}")

        actual_w = int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        actual_h = int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        actual_fps = self._cap.get(cv2.CAP_PROP_FPS)
        log.info(
            "Opened %s: %dx%d @ %.1ffps",
            self.name,
            actual_w,
            actual_h,
            actual_fps,
        )

    def read(self) -> Tuple[Optional[object], Optional[object], float]:
        cv2 = self._cv2
        if self._is_file:
            now = time.monotonic()
            wait = self._frame_interval - (now - self._last_read_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_read_ts = time.monotonic()

        ok, frame = self._cap.read()
        ts = time.monotonic()
        if not ok or frame is None:
            if self._is_file:
                self._cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                ok, frame = self._cap.read()
                ts = time.monotonic()
            if not ok or frame is None:
                return None, None, ts

        if self._flip_h and self._flip_v:
            frame = cv2.flip(frame, -1)
        elif self._flip_h:
            frame = cv2.flip(frame, 1)
        elif self._flip_v:
            frame = cv2.flip(frame, 0)

        if frame.ndim == 2:
            gray = frame
            color = None
        else:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            color = frame
        return gray, color, ts

    def close(self) -> None:
        try:
            self._cap.release()
        except Exception as exc:
            log.debug("Error releasing VideoCapture: %s", exc)


class SyntheticCameraBackend(BaseCamera):
    """Explicit test generator (--source synthetic) producing a moving circular target."""

    name = "synthetic"

    def __init__(self, width: int, height: int, fps: int) -> None:
        import cv2  # type: ignore
        import numpy as np  # type: ignore

        self._cv2 = cv2
        self._np = np
        self._width = int(width)
        self._height = int(height)
        self._interval = 1.0 / float(max(1, fps))
        self._t0 = time.monotonic()
        self._last = 0.0
        self._rng = np.random.default_rng(42)

        # Precompute a subtle metallic background gradient
        yy, xx = np.mgrid[0 : self._height, 0 : self._width]
        bg = 36.0 + 18.0 * np.sin(xx / 95.0) + 12.0 * np.cos(yy / 110.0)
        self._bg = np.clip(bg, 10, 90).astype(np.uint8)
        log.info(
            "Opened synthetic test source: %dx%d @ %dfps (moving 6-16px circle)",
            self._width,
            self._height,
            fps,
        )

    def read(self) -> Tuple[Optional[object], Optional[object], float]:
        now = time.monotonic()
        wait = self._interval - (now - self._last)
        if wait > 0:
            time.sleep(wait)
        ts = time.monotonic()
        self._last = ts
        t = ts - self._t0

        frame = self._bg.copy()

        # Draw subtle distracting rectangle glint far from targets to verify circularity rejection
        self._cv2.rectangle(frame, (26, 26), (86, 32), 215, -1)

        # Target 1: figure-eight bright dot (diameter ~8-16px)
        x1 = int(self._width * 0.42 + self._width * 0.24 * math.sin(t * 1.1))
        y1 = int(self._height * 0.50 + self._height * 0.26 * math.sin(t * 2.2))
        r1 = int(round(5.5 + 2.0 * math.sin(t * 0.7)))
        self._cv2.circle(frame, (x1, y1), r1, 240, -1, lineType=self._cv2.LINE_AA)

        # Target 2: elliptical bright dot (diameter ~10-18px)
        x2 = int(self._width * 0.62 + self._width * 0.20 * math.cos(t * 0.85))
        y2 = int(self._height * 0.46 + self._height * 0.22 * math.sin(t * 0.85))
        r2 = int(round(6.5 + 2.2 * math.cos(t * 0.6)))
        self._cv2.circle(frame, (x2, y2), r2, 232, -1, lineType=self._cv2.LINE_AA)

        # Target 3: smaller target cycling on/off every 5s to verify trail stays drawn after disappearance
        if (t % 10.0) < 6.0:
            x3 = int(self._width * 0.28 + self._width * 0.14 * math.sin(t * 1.6))
            y3 = int(self._height * 0.30 + self._height * 0.14 * math.cos(t * 1.2))
            self._cv2.circle(frame, (x3, y3), 5, 228, -1, lineType=self._cv2.LINE_AA)

        # Small sensor noise
        noise = self._rng.integers(-6, 7, size=frame.shape, dtype=self._np.int16)
        noisy = self._np.clip(frame.astype(self._np.int16) + noise, 0, 255).astype(self._np.uint8)
        return noisy, None, ts

    def close(self) -> None:
        pass


def open_camera(
    source: str,
    device: str,
    width: int,
    height: int,
    fps: int,
    flip_h: bool = False,
    flip_v: bool = False,
    af_mode: str = "continuous",
    af_range: str = "full",
    lens_position: float = 0.0,
) -> BaseCamera:
    """Open the configured camera backend with auto-detection for Raspberry Pi."""
    mode = (source or "auto").strip().lower()

    if mode == "synthetic":
        return SyntheticCameraBackend(width, height, fps)

    if mode == "video":
        return OpenCVCameraBackend(device, width, height, fps, flip_h, flip_v, is_file=True)

    if mode == "picamera":
        return Picamera2Backend(width, height, fps, flip_h, flip_v, af_mode, af_range, lens_position)

    if mode == "v4l2":
        return OpenCVCameraBackend(device, width, height, fps, flip_h, flip_v, is_file=False)

    # Auto mode: prefer native Picamera2 on Raspberry Pi, then fall back to USB V4L2.
    try:
        return Picamera2Backend(width, height, fps, flip_h, flip_v, af_mode, af_range, lens_position)
    except ImportError:
        log.info("Picamera2 not installed — trying V4L2 camera (%s)", device)
    except Exception as exc:
        log.warning("Picamera2 unavailable (%s) — trying V4L2 camera (%s)", exc, device)

    return OpenCVCameraBackend(device, width, height, fps, flip_h, flip_v, is_file=False)
