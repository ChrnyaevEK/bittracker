"""Native Raspberry Pi Camera Module 3 (IMX708) backend using Picamera2 with hardware ISP ScalerCrop."""

from __future__ import annotations

import logging
import time
from typing import Any, Optional, Tuple

from .config import compute_output_size, compute_scaler_crop, select_sensor_mode

log = logging.getLogger("bittracker.camera")


class Picamera2Backend:
    """Raspberry Pi CSI camera via Picamera2 with zero-copy YUV420 luminance, AF, high-FPS mode selection, and direct ScalerCrop."""

    name = "picamera2"

    def __init__(
        self,
        width: int,
        height: int,
        fps: int,
        flip_h: bool = False,
        flip_v: bool = False,
        af_mode: str = "continuous",
        af_range: str = "full",
        lens_position: float = 0.0,
        zoom: float = 1.0,
        pan_x: float = 0.5,
        pan_y: float = 0.5,
    ) -> None:
        from picamera2 import Picamera2  # type: ignore
        import libcamera  # type: ignore
        import numpy as np  # type: ignore

        self._np = np
        self._libcamera = libcamera
        self._picam2 = Picamera2()
        self._base_width = int(width)
        self._base_height = int(height)
        self._width = int(width)
        self._height = int(height)
        self._fps = max(1, min(120, int(fps)))
        self._zoom = float(zoom)
        self._pan_x = float(pan_x)
        self._pan_y = float(pan_y)
        self._transform = libcamera.Transform(
            hflip=1 if flip_h else 0,
            vflip=1 if flip_v else 0,
        )
        self._last_af_mode = af_mode
        self._last_af_range = af_range
        self._last_lens_position: Optional[float] = float(lens_position) if af_mode == "manual" else None

        self._sensor_modes: list[dict[str, Any]] = list(getattr(self._picam2, "sensor_modes", []) or [])
        self._active_sensor_mode: Optional[dict[str, Any]] = None
        self._base_scaler_crop: Optional[Tuple[int, int, int, int]] = None
        self._min_scaler_crop: Tuple[int, int] = (64, 48)
        self._current_scaler_crop: Optional[Tuple[int, int, int, int]] = None
        self.has_autofocus: bool = False
        self.has_scaler_crop: bool = False

        out_w, out_h = compute_output_size(self._base_width, self._base_height, self._zoom)
        self._width, self._height = out_w, out_h
        mode = select_sensor_mode(self._sensor_modes, self._fps, out_w, out_h)
        self._active_sensor_mode = mode

        config = self._make_video_config(out_w, out_h, self._fps, mode, scaler_crop=None)
        self._picam2.configure(config)
        self._picam2.start()

        cam_controls = getattr(self._picam2, "camera_controls", {}) or {}
        self.has_autofocus = "AfMode" in cam_controls
        if self.has_autofocus:
            self.set_focus(af_mode, af_range, lens_position)
        else:
            log.warning("Camera does not advertise AfMode control.")

        self._init_scaler_crop_bounds(cam_controls)
        if self.has_scaler_crop and float(zoom) > 1.001:
            self._apply_scaler_crop_control(self._zoom, self._pan_x, self._pan_y)

        # Explicitly enforce frame duration limits so auto-exposure doesn't drag framerate down.
        self._apply_fps_controls(self._fps)

        time.sleep(0.25)
        mode_desc = f"{mode['size'][0]}x{mode['size'][1]}@{mode['fps']:.0f}" if mode else "auto"
        log.info(
            "Opened Picamera2 camera: %dx%d (base %dx%d) target=%dfps mode=%s (YUV420 Y-plane, AF=%s, ScalerCrop=%s)",
            self._width,
            self._height,
            self._base_width,
            self._base_height,
            self._fps,
            mode_desc,
            f"{af_mode}/{af_range}" if self.has_autofocus else "n/a",
            "yes" if self.has_scaler_crop else "no",
        )

    def _fps_controls(self, fps: int) -> dict[str, Any]:
        target = max(1, min(120, int(fps)))
        frame_us = max(1000, int(round(1_000_000.0 / float(target))))
        return {
            "FrameRate": float(target),
            "FrameDurationLimits": (frame_us, frame_us),
        }

    def _make_video_config(
        self,
        out_w: int,
        out_h: int,
        fps: int,
        sensor_mode: Optional[dict[str, Any]],
        scaler_crop: Optional[Tuple[int, int, int, int]] = None,
    ):
        controls: dict[str, Any] = self._fps_controls(fps)
        if scaler_crop is not None:
            controls["ScalerCrop"] = scaler_crop
        kwargs: dict[str, Any] = {
            "main": {"size": (int(out_w), int(out_h)), "format": "YUV420"},
            "controls": controls,
            "buffer_count": 4,
            "transform": self._transform,
        }
        if sensor_mode is not None:
            sensor_cfg: dict[str, Any] = {"output_size": tuple(sensor_mode["size"])}
            if "bit_depth" in sensor_mode:
                sensor_cfg["bit_depth"] = int(sensor_mode["bit_depth"])
            kwargs["sensor"] = sensor_cfg
        return self._picam2.create_video_configuration(**kwargs)

    def _apply_fps_controls(self, fps: int) -> bool:
        try:
            self._picam2.set_controls(self._fps_controls(fps))
            return True
        except Exception as exc:
            log.warning("Failed to set FrameDurationLimits for %dfps (%s); trying FrameRate only", fps, exc)
            try:
                self._picam2.set_controls({"FrameRate": float(max(1, min(120, int(fps))))})
                return True
            except Exception as exc2:
                log.warning("Failed to set FrameRate=%dfps: %s", fps, exc2)
                return False

    def _init_scaler_crop_bounds(self, cam_controls: dict) -> None:
        if "ScalerCrop" not in cam_controls:
            self.has_scaler_crop = False
            log.warning("Camera does not advertise ScalerCrop control.")
            return

        ctrl_bounds = cam_controls.get("ScalerCrop")
        min_size = (64, 48)
        base_rect: Optional[Tuple[int, int, int, int]] = None

        if isinstance(ctrl_bounds, (tuple, list)) and len(ctrl_bounds) >= 3:
            cmin, cmax, cdef = ctrl_bounds[0], ctrl_bounds[1], ctrl_bounds[2]
            if isinstance(cmin, (tuple, list)) and len(cmin) == 4:
                min_size = (max(64, int(cmin[2])), max(48, int(cmin[3])))
            if isinstance(cdef, (tuple, list)) and len(cdef) == 4 and int(cdef[2]) > 0 and int(cdef[3]) > 0:
                base_rect = (int(cdef[0]), int(cdef[1]), int(cdef[2]), int(cdef[3]))
            elif isinstance(cmax, (tuple, list)) and len(cmax) == 4 and int(cmax[2]) > 0 and int(cmax[3]) > 0:
                base_rect = (int(cmax[0]), int(cmax[1]), int(cmax[2]), int(cmax[3]))

        try:
            meta = self._picam2.capture_metadata()
            if isinstance(meta, dict):
                cur = meta.get("ScalerCrop")
                mx = meta.get("ScalerCropMaximum")
                if isinstance(cur, (tuple, list)) and len(cur) == 4 and int(cur[2]) > 0 and int(cur[3]) > 0:
                    base_rect = (int(cur[0]), int(cur[1]), int(cur[2]), int(cur[3]))
                elif isinstance(mx, (tuple, list)) and len(mx) == 4 and int(mx[2]) > 0 and int(mx[3]) > 0:
                    base_rect = (int(mx[0]), int(mx[1]), int(mx[2]), int(mx[3]))
        except Exception as exc:
            log.debug("Unable to read initial ScalerCrop metadata: %s", exc)

        if base_rect is None:
            props = getattr(self._picam2, "camera_properties", {}) or {}
            px = props.get("PixelArraySize")
            if isinstance(px, (tuple, list)) and len(px) == 2 and int(px[0]) > 0 and int(px[1]) > 0:
                base_rect = (0, 0, int(px[0]), int(px[1]))

        self._min_scaler_crop = min_size
        self._base_scaler_crop = base_rect
        self._current_scaler_crop = base_rect
        self.has_scaler_crop = base_rect is not None

    def _apply_scaler_crop_control(self, zoom: float, pan_x: float, pan_y: float) -> bool:
        if not self.has_scaler_crop or self._base_scaler_crop is None:
            return False
        rect = compute_scaler_crop(
            self._base_scaler_crop,
            zoom,
            pan_x,
            pan_y,
            min_size=self._min_scaler_crop,
        )
        try:
            self._picam2.set_controls({"ScalerCrop": rect})
            self._current_scaler_crop = rect
            log.info(
                "ISP ScalerCrop updated: %s (output=%dx%d, zoom=%.2fx)",
                rect,
                self._width,
                self._height,
                float(zoom),
            )
            return True
        except Exception as exc:
            log.warning("Failed to set ScalerCrop (%s): %s", rect, exc)
            return False

    def _reconfigure(
        self,
        out_w: int,
        out_h: int,
        fps: int,
        sensor_mode: Optional[dict[str, Any]],
        zoom: float,
        pan_x: float,
        pan_y: float,
    ) -> bool:
        rect: Optional[Tuple[int, int, int, int]] = None
        mode_changed = sensor_mode != self._active_sensor_mode
        if self.has_scaler_crop and self._base_scaler_crop is not None and not mode_changed:
            rect = compute_scaler_crop(
                self._base_scaler_crop,
                zoom,
                pan_x,
                pan_y,
                min_size=self._min_scaler_crop,
            )

        stopped = False
        try:
            config = self._make_video_config(out_w, out_h, fps, sensor_mode, scaler_crop=rect)
            self._picam2.stop()
            stopped = True
            self._picam2.configure(config)
            self._picam2.start()

            self._width = int(out_w)
            self._height = int(out_h)
            self._fps = int(fps)
            self._active_sensor_mode = sensor_mode
            self._zoom = float(zoom)
            self._pan_x = float(pan_x)
            self._pan_y = float(pan_y)

            if mode_changed:
                cam_controls = getattr(self._picam2, "camera_controls", {}) or {}
                self._init_scaler_crop_bounds(cam_controls)
                if self.has_scaler_crop and zoom > 1.001:
                    self._apply_scaler_crop_control(zoom, pan_x, pan_y)
            elif rect is not None:
                self._current_scaler_crop = rect

            self._apply_fps_controls(self._fps)
            if self.has_autofocus:
                self.set_focus(
                    self._last_af_mode,
                    self._last_af_range,
                    self._last_lens_position or 0.0,
                )

            mode_desc = (
                f"{sensor_mode['size'][0]}x{sensor_mode['size'][1]}@{sensor_mode['fps']:.0f}"
                if sensor_mode
                else "auto"
            )
            log.info(
                "Reconfigured Picamera2: output=%dx%d target=%dfps mode=%s zoom=%.2fx",
                self._width,
                self._height,
                self._fps,
                mode_desc,
                self._zoom,
            )
            return True
        except Exception as exc:
            log.warning(
                "Failed to reconfigure Picamera2 (%dx%d @ %dfps): %s",
                out_w,
                out_h,
                fps,
                exc,
            )
            if stopped:
                try:
                    fallback_cfg = self._make_video_config(
                        self._width,
                        self._height,
                        self._fps,
                        self._active_sensor_mode,
                        scaler_crop=self._current_scaler_crop,
                    )
                    self._picam2.configure(fallback_cfg)
                    self._picam2.start()
                    self._apply_fps_controls(self._fps)
                    if self.has_autofocus:
                        self.set_focus(
                            self._last_af_mode,
                            self._last_af_range,
                            self._last_lens_position or 0.0,
                        )
                except Exception as restart_exc:
                    log.error("Failed to restart Picamera2 after reconfigure error: %s", restart_exc)
            return False

    def set_fps(self, fps: int) -> bool:
        target = max(1, min(120, int(fps)))
        desired_mode = select_sensor_mode(self._sensor_modes, target, self._width, self._height)
        if desired_mode != self._active_sensor_mode:
            return self._reconfigure(
                self._width,
                self._height,
                target,
                desired_mode,
                self._zoom,
                self._pan_x,
                self._pan_y,
            )
        self._fps = target
        ok = self._apply_fps_controls(target)
        if ok:
            log.info("Capture FPS updated: %dfps (sensor mode unchanged)", target)
        return ok

    def set_crop(self, zoom: float, pan_x: float = 0.5, pan_y: float = 0.5) -> bool:
        if not self.has_scaler_crop or self._base_scaler_crop is None:
            return False

        out_w, out_h = compute_output_size(self._base_width, self._base_height, zoom)
        if (out_w, out_h) != (self._width, self._height):
            desired_mode = select_sensor_mode(self._sensor_modes, self._fps, out_w, out_h)
            if self._reconfigure(out_w, out_h, self._fps, desired_mode, zoom, pan_x, pan_y):
                return True
            # Fallback to updating ScalerCrop without resizing output.
            self._zoom = float(zoom)
            self._pan_x = float(pan_x)
            self._pan_y = float(pan_y)
            return self._apply_scaler_crop_control(zoom, pan_x, pan_y)

        self._zoom = float(zoom)
        self._pan_x = float(pan_x)
        self._pan_y = float(pan_y)
        return self._apply_scaler_crop_control(zoom, pan_x, pan_y)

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
            self._last_af_mode = mode
            self._last_af_range = rng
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
        return self._last_lens_position

    def lock_focus(self, fallback_pos: float = 0.0) -> Tuple[bool, float]:
        if not self.has_autofocus:
            return (False, float(fallback_pos))
        # Read fresh metadata only when explicitly locking focus.
        try:
            meta = self._picam2.capture_metadata()
            val = meta.get("LensPosition") if isinstance(meta, dict) else None
            if val is not None:
                self._last_lens_position = max(0.0, min(15.0, float(val)))
        except Exception as exc:
            log.debug("Unable to read LensPosition metadata on lock: %s", exc)
        pos = fallback_pos if self._last_lens_position is None else self._last_lens_position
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
        req = self._picam2.capture_request()
        ts = time.monotonic()
        try:
            if self.has_autofocus:
                meta = req.get_metadata()
                if isinstance(meta, dict):
                    val = meta.get("LensPosition")
                    if val is not None:
                        self._last_lens_position = max(0.0, min(15.0, float(val)))
            yuv = req.make_array("main")
            if yuv is None:
                return None, None, ts
            # YUV420 first `height` rows are the grayscale Y plane; slice width to ignore row padding.
            gray = self._np.ascontiguousarray(yuv[: self._height, : self._width])
            return gray, None, ts
        finally:
            req.release()

    def close(self) -> None:
        try:
            self._picam2.stop()
            self._picam2.close()
        except Exception as exc:
            log.debug("Error closing Picamera2: %s", exc)
