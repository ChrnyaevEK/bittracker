"""Persistent O(1) trail buffer and live target overlay renderer.

All confirmed track movements are rasterized incrementally onto a persistent
BGR image layer (`_trail_layer`) + mask (`_trail_mask`). Compositing onto the
live video stream takes constant time regardless of how long tracking has run,
so every track remains visible on the video stream until cleared or page reload.
"""

from __future__ import annotations

from typing import Sequence, Tuple

from .association import TrackSnapshot, TrailSegment
from .config import TrackerConfig


class OverlayRenderer:
    """Draws persistent multi-target trails and live target markers."""

    def __init__(self) -> None:
        import cv2  # type: ignore
        import numpy as np  # type: ignore

        self._cv2 = cv2
        self._np = np
        self._trail_layer = None
        self._trail_mask = None
        self._canvas_buf = None
        self._shape: Tuple[int, int] | None = None

    def _ensure_layer(self, height: int, width: int) -> None:
        if self._shape == (height, width) and self._trail_layer is not None:
            return
        np = self._np
        self._shape = (height, width)
        self._trail_layer = np.zeros((height, width, 3), dtype=np.uint8)
        self._trail_mask = np.zeros((height, width), dtype=np.uint8)
        self._canvas_buf = None

    def clear_trails(self) -> None:
        if self._trail_layer is not None:
            self._trail_layer.fill(0)
        if self._trail_mask is not None:
            self._trail_mask.fill(0)

    def scroll_trails(self, height: int, width: int, dy: int) -> None:
        """Shift persistent trails downward by `dy` pixels (waterfall/spectrograph mode)."""
        if dy <= 0 or self._trail_layer is None or self._trail_mask is None:
            return
        if self._shape != (height, width):
            return
        shift = min(height, int(dy))
        if shift >= height:
            self._trail_layer.fill(0)
            self._trail_mask.fill(0)
            return
        self._trail_layer[shift:] = self._trail_layer[:-shift]
        self._trail_mask[shift:] = self._trail_mask[:-shift]
        self._trail_layer[:shift] = 0
        self._trail_mask[:shift] = 0

    def add_segments(
        self,
        height: int,
        width: int,
        segments: Sequence[TrailSegment],
        trace_width: int = 2,
        y0_offset: int = 0,
    ) -> None:
        """Rasterize newly emitted track line segments onto the persistent trail buffer."""
        if not segments:
            return
        self._ensure_layer(height, width)
        cv2 = self._cv2
        layer = self._trail_layer
        mask = self._trail_mask
        assert layer is not None and mask is not None

        thickness = max(1, min(10, int(trace_width)))
        line_type = cv2.LINE_8 if thickness == 1 else cv2.LINE_AA
        dot_radius = max(1, thickness // 2)

        for seg in segments:
            p0 = (int(round(seg.x0)), int(round(seg.y0 + y0_offset)))
            p1 = (int(round(seg.x1)), int(round(seg.y1)))
            if p0 == p1:
                if thickness == 1:
                    x, y = p0
                    if 0 <= x < width and 0 <= y < height:
                        layer[y, x] = seg.color_bgr
                        mask[y, x] = 255
                else:
                    cv2.circle(layer, p0, dot_radius, seg.color_bgr, -1, line_type)
                    cv2.circle(mask, p0, dot_radius, 255, -1, line_type)
            else:
                cv2.line(layer, p0, p1, seg.color_bgr, thickness, line_type)
                cv2.line(mask, p0, p1, 255, thickness, line_type)

    def render(
        self,
        gray,
        color,
        tracks: Sequence[TrackSnapshot],
        cfg: TrackerConfig,
    ):
        """Composite persistent tracks and live markers onto a preview BGR frame."""
        cv2 = self._cv2
        fh, fw = gray.shape[:2]
        if color is not None:
            canvas = color.copy()
        else:
            if self._canvas_buf is None or self._canvas_buf.shape[:2] != (fh, fw):
                self._canvas_buf = self._np.empty((fh, fw, 3), dtype=self._np.uint8)
            cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR, dst=self._canvas_buf)
            canvas = self._canvas_buf

        if not cfg.show_overlay:
            return canvas

        # Composite persistent trail layer (O(1) regardless of trace age or point count)
        if cfg.show_trace and self._trail_layer is not None and self._shape == (fh, fw):
            cv2.copyTo(self._trail_layer, self._trail_mask, canvas)

        # Draw active target markers on top of the persistent trails
        show_symbol = bool(getattr(cfg, "show_target_symbol", True))
        for tr in tracks:
            cx = int(round(tr.x))
            cy = int(round(tr.y))
            rad = max(5, int(round(tr.diameter * 0.5)))

            col = tr.color_bgr if tr.state == "LOCKED" else (60, 195, 255)

            if show_symbol:
                cv2.circle(canvas, (cx, cy), rad + 2, col, 1, cv2.LINE_AA)
                tick = rad + 9
                gap = rad + 3
                cv2.line(canvas, (cx - tick, cy), (cx - gap, cy), col, 1)
                cv2.line(canvas, (cx + gap, cy), (cx + tick, cy), col, 1)
                cv2.line(canvas, (cx, cy - tick), (cx, cy - gap), col, 1)
                cv2.line(canvas, (cx, cy + gap), (cx, cy + tick), col, 1)
                cv2.circle(canvas, (cx, cy), 1, (255, 255, 255), -1)
            else:
                if 0 <= cx < fw and 0 <= cy < fh:
                    canvas[cy, cx] = col

            if cfg.show_labels:
                label = f"#{tr.track_id} ({tr.x:.0f},{tr.y:.0f}) d={tr.diameter:.1f}"
                offset = rad + 9 if show_symbol else 6
                tx = min(max(6, cx + offset), max(6, fw - 170))
                ty = max(16, cy - (rad + 5 if show_symbol else 5))
                cv2.putText(
                    canvas,
                    label,
                    (tx, ty),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.42,
                    (0, 0, 0),
                    3,
                    cv2.LINE_AA,
                )
                cv2.putText(
                    canvas,
                    label,
                    (tx, ty),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.42,
                    col,
                    1,
                    cv2.LINE_AA,
                )

        return canvas
